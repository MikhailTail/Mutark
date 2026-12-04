/**
 * 内置浏览器预览 —— 地址栏 + <webview>（独立渲染进程，可加载真实网页）
 *
 * 为何不用 <iframe>：很多站点（如 skills.sh / GitHub）通过 X-Frame-Options / CSP
 * 禁止被嵌入，iframe 会一片空白。<webview> 是 Electron 的真实浏览器视图，可正常加载。
 * 需要主进程开启 webviewTag，且渲染层页面带 CSP meta。
 */

import { useEffect, useRef, useState } from 'react'
import { IconGlobe } from '../../components/icons'

interface WebviewEl extends HTMLElement {
  loadURL(url: string): Promise<void>
  reload(): void
  canGoBack?(): boolean
  goBack?(): void
  addEventListener(type: string, cb: (e: any) => void): void
  removeEventListener(type: string, cb: (e: any) => void): void
}

function normalize(u: string): string {
  const t = u.trim()
  if (!t) return ''
  return /^https?:\/\//i.test(t) ? t : 'http://' + t
}

export function BrowserPreview({ initialUrl, url: externalUrl }: { initialUrl?: string; url?: string }) {
  const start = externalUrl || initialUrl || ''
  const [url, setUrl] = useState(start || 'http://localhost:3000')
  // current 为空表示尚未打开任何页面 → 展示主题化空状态，不渲染 webview
  const [current, setCurrent] = useState<string>(start)
  const [nonce, setNonce] = useState(0)
  const [loading, setLoading] = useState(false)
  const webviewRef = useRef<WebviewEl | null>(null)

  const go = () => {
    const u = normalize(url)
    if (!u) return
    setUrl(u)
    setCurrent(u)
    setNonce(n => n + 1)
  }

  // 外部（如点击回复中的链接）传入新地址时，跟随导航
  useEffect(() => {
    if (!externalUrl) return
    setUrl(externalUrl)
    setCurrent(externalUrl)
    setNonce(n => n + 1)
  }, [externalUrl])

  useEffect(() => {
    const wv = webviewRef.current
    if (!wv) return
    const onStart = () => setLoading(true)
    const onStop = () => {
      setLoading(false)
      // 同步地址栏为实际地址（含重定向）
      try {
        const real = (wv as any).getURL?.()
        if (real && /^https?:\/\//i.test(real)) setUrl(real)
      } catch {
        /* ignore */
      }
    }
    const onFail = () => setLoading(false)
    wv.addEventListener('did-start-loading', onStart)
    wv.addEventListener('did-stop-loading', onStop)
    wv.addEventListener('did-fail-load', onFail)
    return () => {
      wv.removeEventListener('did-start-loading', onStart)
      wv.removeEventListener('did-stop-loading', onStop)
      wv.removeEventListener('did-fail-load', onFail)
    }
  }, [current, nonce])

  return (
    <div className="browser-preview">
      <div className="bp-bar">
        <button
          className="bp-btn"
          onClick={() => (current ? (webviewRef.current?.reload(), setNonce(n => n + 1)) : undefined)}
          title="刷新"
          disabled={!current}
        >
          ↻
        </button>
        <input
          className="bp-url"
          value={url}
          onChange={e => setUrl(e.target.value)}
          onKeyDown={e => e.key === 'Enter' && go()}
          placeholder="https://example.com"
          spellCheck={false}
        />
        <button className="bp-btn primary" onClick={go} disabled={!url.trim()}>
          打开
        </button>
      </div>
      {current ? (
        <>
          {loading && <div className="bp-loading">加载中…</div>}
          <webview
            key={nonce}
            ref={webviewRef as any}
            className="bp-frame"
            src={current}
            partition="persist:mutark-browser"
          />
        </>
      ) : (
        <div className="bp-empty">
          <IconGlobe size={40} />
          <div className="bp-empty-title">还没有打开网页</div>
          <div className="bp-empty-hint">在上方输入地址，或点击对话里的链接</div>
        </div>
      )}
    </div>
  )
}
