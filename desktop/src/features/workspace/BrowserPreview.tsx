/**
 * 内置浏览器预览 —— 多标签页 + 地址栏 + <webview>（独立渲染进程，可加载真实网页）
 *
 * 为何不用 <iframe>：很多站点（如 skills.sh / GitHub）通过 X-Frame-Options / CSP
 * 禁止被嵌入，iframe 会一片空白。<webview> 是 Electron 的真实浏览器视图，可正常加载。
 */

import { memo, useCallback, useEffect, useRef, useState } from 'react'
import { IconGlobe, IconPlus } from '../../components/icons'

interface WebviewEl extends HTMLElement {
  loadURL(url: string): Promise<void>
  reload(): void
  getURL?: () => string
  getTitle?: () => string
  addEventListener(type: string, cb: (e: any) => void): void
  removeEventListener(type: string, cb: (e: any) => void): void
}

interface BrowserTab {
  id: string
  /** 当前展示于地址栏的 URL（页面内跳转后同步更新） */
  url: string
  /** 仅用于初始化或显式导航的 src（不随 did-stop-loading 回写，避免触发二次导航） */
  navSrc: string
  title: string
  nonce: number
  loading: boolean
}

function normalize(u: string): string {
  const t = u.trim()
  if (!t) return ''
  return /^https?:\/\//i.test(t) ? t : 'https://' + t
}

function hostLabel(rawUrl: string): string {
  if (!rawUrl) return '新标签页'
  try {
    return new URL(rawUrl).hostname.replace(/^www\./, '') || rawUrl
  } catch {
    return rawUrl
  }
}

let tabSeq = 1
function makeTab(url: string): BrowserTab {
  return {
    id: `bt-${tabSeq++}`,
    url,
    navSrc: url,
    title: hostLabel(url),
    nonce: 1,
    loading: !!url,
  }
}

const TabWebview = memo(function TabWebview({
  tab,
  active,
  onMeta,
  webviewMap,
}: {
  tab: BrowserTab
  active: boolean
  onMeta: (id: string, patch: Partial<BrowserTab>) => void
  webviewMap: React.MutableRefObject<Map<string, WebviewEl>>
}) {
  const ref = useRef<WebviewEl | null>(null)
  const onMetaRef = useRef(onMeta)
  onMetaRef.current = onMeta

  useEffect(() => {
    const wv = ref.current
    if (!wv) return
    webviewMap.current.set(tab.id, wv)
    const onStart = () => onMetaRef.current(tab.id, { loading: true })
    const onStop = () => {
      try {
        const real = wv.getURL?.()
        const realTitle = wv.getTitle?.()
        onMetaRef.current(tab.id, {
          loading: false,
          ...(real && /^https?:\/\//i.test(real) ? { url: real } : {}),
          ...(realTitle ? { title: realTitle } : {}),
        })
      } catch {
        onMetaRef.current(tab.id, { loading: false })
      }
    }
    const onTitle = (e: any) => {
      if (typeof e?.title === 'string' && e.title.trim()) {
        onMetaRef.current(tab.id, { title: e.title.trim() })
      }
    }
    const onFail = () => onMetaRef.current(tab.id, { loading: false })
    wv.addEventListener('did-start-loading', onStart)
    wv.addEventListener('did-stop-loading', onStop)
    wv.addEventListener('page-title-updated', onTitle)
    wv.addEventListener('did-fail-load', onFail)
    return () => {
      webviewMap.current.delete(tab.id)
      wv.removeEventListener('did-start-loading', onStart)
      wv.removeEventListener('did-stop-loading', onStop)
      wv.removeEventListener('page-title-updated', onTitle)
      wv.removeEventListener('did-fail-load', onFail)
    }
  }, [tab.id, tab.nonce, webviewMap])

  return (
    <webview
      key={tab.nonce}
      ref={ref as any}
      className="bp-frame"
      style={{ display: active ? undefined : 'none' }}
      src={tab.navSrc}
      partition="persist:mutark-browser"
    />
  )
})

export function BrowserPreview({ initialUrl, url: externalUrl }: { initialUrl?: string; url?: string }) {
  const start = externalUrl || initialUrl || ''
  const [tabs, setTabs] = useState<BrowserTab[]>(() => (start ? [makeTab(start)] : []))
  const [activeId, setActiveId] = useState<string | null>(() => (tabs[0]?.id ?? null))
  const [urlInput, setUrlInput] = useState<string>(start)
  const webviewMap = useRef<Map<string, WebviewEl>>(new Map())

  const activeTab = tabs.find(t => t.id === activeId) ?? null

  // 切换激活 tab 时同步地址栏
  useEffect(() => {
    setUrlInput(activeTab?.url ?? '')
  }, [activeId, activeTab?.url])

  // 外部（如点击对话中的链接）传入新地址时，打开新 tab（已存在相同 url 则直接切换）
  useEffect(() => {
    if (!externalUrl) return
    const u = normalize(externalUrl)
    if (!u) return
    setTabs(prev => {
      const hit = prev.find(t => t.url === u)
      if (hit) {
        setActiveId(hit.id)
        return prev
      }
      const next = makeTab(u)
      setActiveId(next.id)
      return [...prev, next]
    })
  }, [externalUrl])

  const updateTabMeta = useCallback((id: string, patch: Partial<BrowserTab>) => {
    setTabs(prev => prev.map(t => (t.id === id ? { ...t, ...patch } : t)))
  }, [])

  const go = () => {
    const u = normalize(urlInput)
    if (!u) return
    setUrlInput(u)
    if (activeTab) {
      setTabs(prev =>
        prev.map(t =>
          t.id === activeTab.id
            ? { ...t, url: u, navSrc: u, title: hostLabel(u), nonce: t.nonce + 1, loading: true }
            : t,
        ),
      )
    } else {
      const next = makeTab(u)
      setTabs([next])
      setActiveId(next.id)
    }
  }

  const addBlankTab = () => {
    const next = makeTab('')
    setTabs(prev => [...prev, next])
    setActiveId(next.id)
    setUrlInput('')
  }

  const closeTab = (id: string) => {
    setTabs(prev => {
      const idx = prev.findIndex(t => t.id === id)
      if (idx < 0) return prev
      const next = prev.filter(t => t.id !== id)
      if (activeId === id) {
        const fallback = next[Math.min(idx, next.length - 1)] ?? null
        setActiveId(fallback?.id ?? null)
      }
      return next
    })
  }

  const reloadActive = () => {
    if (!activeTab || !activeTab.url) return
    const wv = webviewMap.current.get(activeTab.id)
    try {
      wv?.reload()
    } catch {
      updateTabMeta(activeTab.id, { nonce: activeTab.nonce + 1, loading: true })
    }
  }

  return (
    <div className="browser-preview">
      {/* 多标签页 tab 条（打开网页或新建标签页后展示） */}
      {tabs.length > 0 && (
        <div className="bp-tabs" role="tablist" aria-label="浏览器标签页">
          <div className="bp-tabs-scroll">
            {tabs.map(t => {
              const isActive = t.id === activeId
              return (
                <div
                  key={t.id}
                  role="tab"
                  aria-selected={isActive}
                  className={`bp-tab ${isActive ? 'active' : ''}`}
                  title={t.url || t.title}
                  onClick={() => setActiveId(t.id)}
                >
                  <span className={`bp-tab-icon ${t.loading ? 'loading' : ''}`} aria-hidden="true">
                    <IconGlobe size={12} />
                  </span>
                  <span className="bp-tab-title">{t.title || '新标签页'}</span>
                  <button
                    type="button"
                    className="bp-tab-close"
                    title="关闭标签页"
                    aria-label="关闭标签页"
                    onClick={e => {
                      e.stopPropagation()
                      closeTab(t.id)
                    }}
                  >
                    ×
                  </button>
                </div>
              )
            })}
          </div>
          <button
            type="button"
            className="bp-tab-add"
            title="新建标签页"
            aria-label="新建标签页"
            onClick={addBlankTab}
          >
            <IconPlus size={13} />
          </button>
        </div>
      )}

      <div className="bp-bar">
        <button
          className="bp-btn"
          onClick={reloadActive}
          title="刷新"
          disabled={!activeTab?.url}
        >
          ↻
        </button>
        <input
          className="bp-url"
          value={urlInput}
          onChange={e => setUrlInput(e.target.value)}
          onKeyDown={e => e.key === 'Enter' && go()}
          placeholder="https://example.com"
          spellCheck={false}
        />
        <button className="bp-btn primary" onClick={go} disabled={!urlInput.trim()}>
          打开
        </button>
      </div>

      {tabs.some(t => !!t.url) ? (
        <div className="bp-stage">
          {activeTab?.loading && <div className="bp-loading">加载中…</div>}
          {tabs.map(t =>
            t.url ? (
              <TabWebview
                key={t.id}
                tab={t}
                active={t.id === activeId}
                onMeta={updateTabMeta}
                webviewMap={webviewMap}
              />
            ) : null,
          )}
          {activeTab && !activeTab.url && (
            <div className="bp-empty">
              <IconGlobe size={40} />
              <div className="bp-empty-title">新标签页</div>
              <div className="bp-empty-hint">在上方地址栏输入网址并按 Enter 打开</div>
            </div>
          )}
        </div>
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
