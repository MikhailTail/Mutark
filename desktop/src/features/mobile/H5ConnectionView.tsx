/**
 * 局域网 H5 手动连接 / 断网重试入口 —— 移植自 cc-haha H5ConnectionView.tsx
 */

import { useState, type FormEvent } from 'react'
import { readStoredH5Connection, saveAndVerifyH5Connection } from '../../lib/mobileRuntime'

export interface H5ConnectionViewProps {
  initialServerUrl?: string | null
  error?: string | null
  onConnected: (conn: { baseUrl: string; token: string }) => void
}

export function H5ConnectionView({ initialServerUrl, error: initialError, onConnected }: H5ConnectionViewProps) {
  const [serverUrl, setServerUrl] = useState(initialServerUrl ?? window.location.origin)
  const [token, setToken] = useState('')
  const [error, setError] = useState(initialError ?? '')
  const [submitting, setSubmitting] = useState(false)

  const remembered = readStoredH5Connection()
  const normalizedInput = serverUrl.trim().replace(/\/+$/, '')
  const canRetrySaved = Boolean(remembered.token && remembered.serverUrl === normalizedInput)

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault()
    setSubmitting(true)
    setError('')
    try {
      const conn = await saveAndVerifyH5Connection(serverUrl, token)
      onConnected(conn)
    } catch (err) {
      setError((err as Error).message || '无法连接到电脑，请检查局域网地址与令牌。')
    } finally {
      setSubmitting(false)
    }
  }

  const handleRetrySaved = async () => {
    if (!remembered.token) return
    setSubmitting(true)
    setError('')
    try {
      const conn = await saveAndVerifyH5Connection(serverUrl, remembered.token)
      onConnected(conn)
    } catch (err) {
      setError((err as Error).message || '重试连接失败，请确认电脑仍在运行。')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <main className="m-gate-shell">
      <section className="m-gate-card">
        <div className="m-gate-brand">
          <img className="m-gate-logo" src="./icon-256.png" alt="Mutark" />
          <h1>连接 Mutark 电脑端</h1>
          <p className="m-gate-sub">输入电脑「设置 → 手机连接 → 同一 Wi-Fi」中的服务器地址和访问令牌，或直接扫码。</p>
        </div>

        <form className="m-gate-form" onSubmit={handleSubmit}>
          <label className="m-gate-field">
            <span>服务器地址</span>
            <input
              type="url"
              placeholder="http://192.168.1.20:xxxx"
              value={serverUrl}
              onChange={e => setServerUrl(e.target.value)}
              autoComplete="url"
              required
            />
          </label>
          <label className="m-gate-field">
            <span>访问令牌</span>
            <input
              type="password"
              placeholder="mh5_..."
              value={token}
              onChange={e => setToken(e.target.value)}
              autoComplete="current-password"
              required
            />
          </label>

          {error && (
            <div className="m-gate-status err" role="alert">
              <p>{error}</p>
            </div>
          )}

          <button type="submit" className="m-btn primary lg" disabled={submitting}>
            {submitting ? '连接中…' : '连接'}
          </button>

          {canRetrySaved && (
            <button
              type="button"
              className="m-btn secondary lg"
              disabled={submitting}
              onClick={() => void handleRetrySaved()}
            >
              使用已保存的凭据重试
            </button>
          )}
        </form>
      </section>
    </main>
  )
}
