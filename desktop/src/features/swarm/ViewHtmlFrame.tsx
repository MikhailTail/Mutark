/**
 * ViewHtmlFrame —— narrator 自定义页的沙箱 iframe
 *
 * 安全：
 *   - iframe sandbox="allow-scripts"（无 same-origin / 网络 / 表单 / 弹窗）
 *   - srcdoc 内 CSP: default-src 'none'; script/style unsafe-inline; img data:; connect-src 'none'
 *   - 父层只接受来自该 iframe contentWindow 的已知消息；动作再按类型过滤
 */

import { useEffect, useMemo, useRef, useState } from 'react'
import { fetchSwarmViewHtml } from '../../api/client'
import type { SwarmMemberView, SwarmViewFile } from '../../stores/swarmStore'

interface ViewHtmlFrameProps {
  baseUrl: string
  sessionId: string
  view: SwarmViewFile | null
  members: Record<string, SwarmMemberView>
  coordinator: SwarmMemberView | null
  headSeq: number
  onJumpSeq: (seq: number) => void
  onJumpMember: (name: string) => void
  onFeedback: (text: string) => void
}

const THEME_TOKENS = [
  '--background',
  '--foreground',
  '--card',
  '--border',
  '--primary',
  '--muted-foreground',
  '--font-family',
  '--panel',
  '--text',
  '--dim',
  '--accent',
  '--green',
  '--red',
  '--yellow',
]

function themeCss(): string {
  try {
    const cs = getComputedStyle(document.documentElement)
    const vars = THEME_TOKENS.map(t => {
      const v = cs.getPropertyValue(t).trim()
      return v ? `${t}:${v}` : ''
    })
      .filter(Boolean)
      .join(';')
    return `:root{${vars};color-scheme:dark;font-family:var(--font-family,system-ui,sans-serif);background:var(--background,#17181b);color:var(--foreground,#e6e6e6);}body{margin:0;padding:12px;background:var(--background,#17181b);color:var(--foreground,#e6e6e6);font-size:13px;}`
  } catch {
    return 'body{margin:0;padding:12px;background:#17181b;color:#e6e6e6;font-size:13px;}'
  }
}

const BRIDGE = `
window.narrator = (function(){
  var view = null, meta = {};
  var cbs = [];
  function post(msg){ parent.postMessage(msg, '*'); }
  window.addEventListener('message', function(ev){
    var d = ev.data || {};
    if (d.type === 'DATA_UPDATE') { view = d.view; meta = d.meta || {}; cbs.forEach(function(cb){ try { cb(view, meta); } catch(e) { post({type:'ERROR', message:String(e)}); } }); }
  });
  return {
    get data(){ return view; },
    get meta(){ return meta; },
    onData: function(fn){ cbs.push(fn); if (view) { try { fn(view, meta); } catch(e) { post({type:'ERROR', message:String(e)}); } } },
    navigate: function(action){ post({type:'NAVIGATE', action: action}); },
    feedback: function(id){ post({type:'FEEDBACK_INTENT', target_id: id}); }
  };
})();
function __ready(){ parent.postMessage({type:'READY'}, '*'); }
if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', __ready); else __ready();
`

export function ViewHtmlFrame({
  baseUrl,
  sessionId,
  view,
  members,
  coordinator,
  headSeq,
  onJumpSeq,
  onJumpMember,
  onFeedback,
}: ViewHtmlFrameProps) {
  const iframeRef = useRef<HTMLIFrameElement | null>(null)
  const [html, setHtml] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [reloadToken, setReloadToken] = useState(0)
  const [height, setHeight] = useState(360)
  const [rendered, setRendered] = useState(false)
  const [feedbackDraft, setFeedbackDraft] = useState<{ targetId: string; text: string } | null>(null)

  useEffect(() => {
    const controller = new AbortController()
    let alive = true
    setError(null)
    setHtml(null)
    setRendered(false)
    fetchSwarmViewHtml(baseUrl, sessionId, controller.signal)
      .then(text => {
        if (!alive) return
        if (!text) setError('view.html 不可用')
        else setHtml(text)
      })
      .catch(err => {
        if (alive && !controller.signal.aborted) setError((err as Error).message)
      })
    return () => {
      alive = false
      controller.abort()
    }
  }, [baseUrl, sessionId, reloadToken])

  const srcdoc = useMemo(() => {
    if (!html) return ''
    const csp =
      "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; font-src data:; connect-src 'none'; frame-src 'none'; object-src 'none'; form-action 'none'; base-uri 'none'\">"
    return `<!doctype html><html><head><meta charset="utf-8">${csp}<style>${themeCss()}</style><script>${BRIDGE}</script></head><body>${html}</body></html>`
  }, [html])

  useEffect(() => {
    const onMsg = (ev: MessageEvent) => {
      const iframe = iframeRef.current
      if (!iframe || ev.source !== iframe.contentWindow) return
      // 仅接受沙箱 srcDoc 的不透明源 "null"，阻断自导航到外部站点的消息交互
      if (ev.origin !== 'null') return
      const d = ev.data as Record<string, unknown>
      if (!d || typeof d.type !== 'string') return
      if (d.type === 'READY') {
        iframe.contentWindow?.postMessage(
          {
            type: 'DATA_UPDATE',
            view,
            meta: {
              head: headSeq,
              members: [
                ...(coordinator ? [{ name: 'coordinator', role: 'coordinator', status: coordinator.state }] : []),
                ...Object.values(members).map(m => ({ name: m.name, role: m.role, status: m.state })),
              ],
            },
          },
          '*',
        )
      } else if (d.type === 'RENDERED') {
        setRendered(true)
        const h = Number((d as { height?: number }).height ?? 0)
        if (Number.isFinite(h) && h > 0) setHeight(Math.max(120, Math.min(20000, h)))
      } else if (d.type === 'ERROR') {
        setError(String((d as { message?: string }).message ?? 'view.html 渲染失败'))
      } else if (d.type === 'NAVIGATE') {
        const action = (d as { action?: { type?: string; target?: string | number } }).action
        if (!action) return
        if (action.type === 'open_conv' && typeof action.target === 'string') onJumpMember(action.target)
        else if (action.type === 'board_post' && action.target !== undefined) onJumpSeq(Number(action.target))
        else if (action.type === 'url' && typeof action.target === 'string' && /^https:\/\//.test(action.target)) {
          if (window.mutarkHost?.openExternal) void window.mutarkHost.openExternal(action.target)
          else window.open(action.target, '_blank', 'noopener,noreferrer')
        }
      } else if (d.type === 'FEEDBACK_INTENT') {
        const id = String((d as { target_id?: string }).target_id ?? '')
        if (!/^[a-z0-9-]{1,40}$/.test(id)) return
        // Electron 不支持 window.prompt()，使用应用内反馈输入栏替代
        setFeedbackDraft({ targetId: id, text: `user feedback on card ${id}: ` })
      }
    }
    window.addEventListener('message', onMsg)
    return () => window.removeEventListener('message', onMsg)
  }, [view, members, coordinator, headSeq, onJumpSeq, onJumpMember, onFeedback])

  // view 变化 → 增量推送（不重载 iframe）
  useEffect(() => {
    if (!rendered) return
    iframeRef.current?.contentWindow?.postMessage(
      {
        type: 'DATA_UPDATE',
        view,
        meta: {
          head: headSeq,
          members: [
            ...(coordinator ? [{ name: 'coordinator', role: 'coordinator', status: coordinator.state }] : []),
            ...Object.values(members).map(m => ({ name: m.name, role: m.role, status: m.state })),
          ],
        },
      },
      '*',
    )
  }, [view, rendered, members, coordinator, headSeq])

  if (error) {
    return (
      <div className="swarm-viewhtml-error">
        自定义视图不可用：{error}
        <button className="swarm-link" onClick={() => setReloadToken(v => v + 1)}>
          重试
        </button>
      </div>
    )
  }
  if (!html) return <div className="swarm-dim">加载自定义视图…</div>

  return (
    <div className="swarm-viewhtml">
      {feedbackDraft && (
        <form
          className="swarm-feedback-bar"
          style={{ display: 'flex', gap: 8, padding: '8px 10px', alignItems: 'center' }}
          onSubmit={e => {
            e.preventDefault()
            const trimmed = feedbackDraft.text.trim()
            if (trimmed) onFeedback(trimmed)
            setFeedbackDraft(null)
          }}
        >
          <input
            type="text"
            value={feedbackDraft.text}
            autoFocus
            style={{ flex: 1 }}
            placeholder={`对卡片 ${feedbackDraft.targetId} 的反馈…`}
            onChange={e => setFeedbackDraft({ ...feedbackDraft, text: e.target.value })}
          />
          <button type="submit" className="swarm-link">发送反馈</button>
          <button type="button" className="swarm-link" onClick={() => setFeedbackDraft(null)}>取消</button>
        </form>
      )}
      <div className="swarm-viewhtml-label">narrator 视图 · AI 生成</div>
      <iframe
        ref={iframeRef}
        title="swarm overview"
        sandbox="allow-scripts"
        srcDoc={srcdoc}
        style={{ height }}
        className="swarm-viewhtml-frame"
      />
    </div>
  )
}
