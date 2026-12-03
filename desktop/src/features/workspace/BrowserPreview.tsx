/** 内置浏览器预览 —— 输入 URL 用 iframe 渲染（地址栏 + 刷新/打开） */
import { useState } from 'react'
import { IconGlobe } from '../../components/icons'

export function BrowserPreview({ initialUrl }: { initialUrl?: string }) {
  const [url, setUrl] = useState(initialUrl ?? 'http://localhost:3000')
  // current 为空表示尚未打开任何页面 → 展示主题化空状态，不渲染 iframe（避免露出白底）
  const [current, setCurrent] = useState<string>(initialUrl ?? '')
  const [nonce, setNonce] = useState(0)

  const go = () => {
    let u = url.trim()
    if (!u) return
    if (!/^https?:\/\//i.test(u)) u = 'http://' + u
    setUrl(u)
    setCurrent(u)
    setNonce(n => n + 1)
  }

  return (
    <div className="browser-preview">
      <div className="bp-bar">
        <button className="bp-btn" onClick={() => current && setNonce(n => n + 1)} title="刷新" disabled={!current}>
          ↻
        </button>
        <input
          className="bp-url"
          value={url}
          onChange={e => setUrl(e.target.value)}
          onKeyDown={e => e.key === 'Enter' && go()}
          placeholder="http://localhost:3000"
          spellCheck={false}
        />
        <button className="bp-btn primary" onClick={go} disabled={!url.trim()}>
          打开
        </button>
      </div>
      {current ? (
        <iframe
          key={nonce}
          className="bp-frame"
          src={current}
          title="preview"
          sandbox="allow-scripts allow-same-origin allow-forms allow-popups"
        />
      ) : (
        <div className="bp-empty">
          <IconGlobe size={40} />
          <div className="bp-empty-title">还没有打开网页</div>
          <div className="bp-empty-hint">在上方输入地址后点击「打开」</div>
        </div>
      )}
    </div>
  )
}
