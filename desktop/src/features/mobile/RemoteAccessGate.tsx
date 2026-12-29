/**
 * 公网外出访问配对门控 —— 移植自 cc-haha desktop/src/pages/RemoteAccess.tsx
 *
 * 状态机（6 态完整还原）：
 *   loading → pair（首帧前已从地址栏清除 #pair=，输入设备名请求配对）
 *          → pending（1.5s 轮询 claim，等待电脑端人工批准）
 *          → ready（获得 30 天 HttpOnly Cookie；每 30s 及切回前台巡检防撤销滞后）
 *          | unpaired（配对码过期/被拒/被撤销，引导在电脑重新扫码）
 *          | error（网络失败；点重试先探 session 防止 Cookie 已送达但响应丢失）
 */

import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { RemoteApiError, detectClientOsHint, remoteAccessApi } from '../../api/mobileConnect'

type GateState = 'loading' | 'pair' | 'pending' | 'ready' | 'error' | 'unpaired'

function defaultDeviceName(): string {
  if (typeof navigator === 'undefined') return '我的手机'
  const ua = navigator.userAgent
  if (/iPad/i.test(ua) || (/Macintosh/i.test(ua) && (navigator.maxTouchPoints || 0) > 1)) return 'iPad 浏览器'
  if (/iPhone/i.test(ua)) return 'iPhone 浏览器'
  if (/Android/i.test(ua)) return /Mobile/i.test(ua) ? 'Android 手机' : 'Android 平板'
  return '手机浏览器'
}

export function RemoteAccessGate({ children }: { children: ReactNode }) {
  const secretRef = useRef<string | null>(null)
  const initializedRef = useRef(false)

  // 在首帧绘制与任何 API 请求前提取并擦除 #pair=，防止进入浏览器历史记录或截屏泄露
  useLayoutEffect(() => {
    if (initializedRef.current) return
    initializedRef.current = true
    secretRef.current = new URLSearchParams(window.location.hash.slice(1)).get('pair')
    if (secretRef.current) {
      window.history.replaceState(null, '', window.location.pathname + window.location.search)
    }
  }, [])

  const [state, setState] = useState<GateState>('loading')
  const [name, setName] = useState<string>(defaultDeviceName)
  const [claim, setClaim] = useState<{ id: string; claimSecret: string } | null>(null)
  const [errDetail, setErrDetail] = useState<string | null>(null)

  // 启动检查当前浏览器 Cookie 会话状态
  useEffect(() => {
    let active = true
    remoteAccessApi
      .session()
      .then(res => {
        if (!active) return
        setState(res.authenticated ? 'ready' : secretRef.current ? 'pair' : 'unpaired')
      })
      .catch(() => {
        if (active) setState('error')
      })
    return () => {
      active = false
    }
  }, [])

  // 等待桌面批准：每 1.5s 轮询 claim
  useEffect(() => {
    if (!claim || state !== 'pending') return
    let active = true
    let timer: ReturnType<typeof setTimeout> | undefined
    const poll = async () => {
      try {
        const res = await remoteAccessApi.claim(claim.id, claim.claimSecret, detectClientOsHint())
        if (!active) return
        if (res.status === 'approved') {
          setClaim(null)
          // 立即确认浏览器实际接受并回传了安全 Cookie，避免「阻止所有 Cookie」的无痕窗口误入主页后死循环断连
          const verified = await remoteAccessApi.session().catch(() => null)
          if (!active) return
          if (verified && !verified.authenticated) {
            setErrDetail('当前浏览器的无痕/隐私设置阻止了 Cookie 保存，无法维持安全会话。请关闭「阻止所有 Cookie」或改用普通浏览标签页重新扫码。')
            setState('unpaired')
            return
          }
          setState('ready')
        } else if (res.status === 'rejected') {
          setClaim(null)
          setErrDetail('电脑端拒绝了这次配对请求，请重新生成配对二维码。')
          setState('unpaired')
        } else {
          timer = setTimeout(() => void poll(), 1500)
        }
      } catch (err) {
        if (!active) return
        if (err instanceof RemoteApiError && err.status === 401) {
          setClaim(null)
          setErrDetail('配对请求已过期，请在电脑端重新生成配对二维码。')
          setState('unpaired')
        } else {
          setState('error')
        }
      }
    }
    void poll()
    return () => {
      active = false
      if (timer) clearTimeout(timer)
    }
  }, [claim, state])

  // 已就绪态：30s 定时 + 切回前台/聚焦时巡检授权是否被桌面撤销
  useEffect(() => {
    if (state !== 'ready') return
    secretRef.current = null
    let active = true
    const check = () => {
      if (document.visibilityState === 'hidden') return
      void remoteAccessApi
        .session()
        .then(res => {
          if (active && !res.authenticated) {
            setErrDetail('该设备的访问授权已过期或被电脑端撤销，请重新扫码配对。')
            setState('unpaired')
          }
        })
        .catch(() => {
          /* 瞬时网络波动由聊天 WebSocket 重连处理，不踢回未配对页 */
        })
    }
    const timer = setInterval(check, 30_000)
    window.addEventListener('focus', check)
    document.addEventListener('visibilitychange', check)
    return () => {
      active = false
      clearInterval(timer)
      window.removeEventListener('focus', check)
      document.removeEventListener('visibilitychange', check)
    }
  }, [state])

  const handleRetry = async () => {
    setState('loading')
    setErrDetail(null)
    try {
      // 若上一次 claim 响应丢失但 Set-Cookie 实际已写入，先探 session 即可直接放行
      const session = await remoteAccessApi.session()
      if (session.authenticated) {
        setClaim(null)
        setState('ready')
      } else if (claim) {
        setState('pending')
      } else {
        setState(secretRef.current ? 'pair' : 'unpaired')
      }
    } catch {
      setState('error')
    }
  }

  const handlePair = async () => {
    if (!secretRef.current || !name.trim()) return
    setState('loading')
    setErrDetail(null)
    try {
      const result = await remoteAccessApi.pair(secretRef.current, name.trim(), detectClientOsHint())
      secretRef.current = null
      setClaim(result)
      setState('pending')
    } catch (err) {
      if (err instanceof RemoteApiError && err.status === 401) {
        secretRef.current = null
        setClaim(null)
        setErrDetail('配对二维码已过期或已被使用，请在电脑端重新生成二维码。')
        setState('unpaired')
      } else {
        setState('error')
      }
    }
  }

  if (state === 'ready') return <>{children}</>

  const isWaiting = state === 'loading' || state === 'pending'
  const statusText =
    state === 'pair'
      ? '为这台手机浏览器命名，提交后在电脑上点击「允许配对」。'
      : state === 'pending'
        ? '请在电脑端的 Mutark「手机连接」页核对并点击「允许配对」，批准后会自动进入。'
        : state === 'error'
          ? '连接或配对请求失败。请检查手机网络后重试，或在电脑重新生成二维码。'
          : state === 'unpaired'
            ? errDetail || '请在电脑「设置 → 手机连接 → 外出连接」生成新二维码，再用手机扫码。'
            : '正在检查配对状态…'

  return (
    <main className="m-gate-shell">
      <div className="m-gate-card">
        <div className="m-gate-brand">
          <img className={`m-gate-logo ${state === 'pending' ? 'pulsing' : ''}`} src="./icon-256.png" alt="Mutark" />
          <h1>{state === 'pending' ? '去电脑上批准这台手机' : 'Mutark 手机连接'}</h1>
        </div>

        <div className={`m-gate-status ${state === 'error' ? 'err' : state === 'pending' ? 'pending' : ''}`} role={state === 'error' ? 'alert' : 'status'}>
          {isWaiting && <span className="m-spinner" aria-hidden="true" />}
          <p>{statusText}</p>
        </div>

        {state === 'pair' && (
          <form
            className="m-gate-form"
            onSubmit={e => {
              e.preventDefault()
              void handlePair()
            }}
          >
            <label className="m-gate-field">
              <span>设备名称</span>
              <input
                value={name}
                maxLength={80}
                placeholder="例如：我的 iPhone"
                onChange={e => setName(e.target.value)}
                required
              />
            </label>
            <button type="submit" className="m-btn primary lg" disabled={!name.trim()}>
              请求配对
            </button>
          </form>
        )}

        {state === 'pending' && (
          <div className="m-gate-badge">
            <span>请求设备：{name}</span>
          </div>
        )}

        {state === 'error' && (
          <button type="button" className="m-btn secondary lg" onClick={() => void handleRetry()}>
            重试
          </button>
        )}
      </div>
    </main>
  )
}
