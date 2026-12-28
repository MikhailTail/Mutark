/**
 * 局域网（同一 Wi-Fi）手机配对审批门控 —— 与 RemoteAccessGate 对齐的 6 态约束模型
 *
 * 解决扫码无约束直连问题：
 *   - 局域网二维码携带 5 分钟一次性 `#lanPair=<secret>`（非静态主令牌）；
 *   - 首帧前从地址栏擦除 `#lanPair=`，引导手机端命名设备并点击「请求配对」；
 *   - 电脑端在「设置 → 手机连接 → 同一 Wi-Fi」确认并点击「允许配对」后，签发 30 天设备专属令牌（mh5d_...）；
 *   - 已配对态每 30 秒及切回前台巡检一次，桌面撤销该设备后立刻退出并拦截访问；
 *   - 同时保留底部折叠入口，允许高级用户手动输入服务器地址与访问令牌。
 */

import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { RemoteApiError, detectClientOsHint, lanPairApi } from '../../api/mobileConnect'
import {
  clearStoredH5Connection,
  readStoredH5Connection,
  rememberVerifiedH5Connection,
} from '../../lib/mobileRuntime'
import { H5ConnectionView } from './H5ConnectionView'

type GateState = 'loading' | 'pair' | 'pending' | 'ready' | 'error' | 'unpaired' | 'manual'

function defaultDeviceName(): string {
  if (typeof navigator === 'undefined') return '我的手机'
  const ua = navigator.userAgent
  if (/iPad/i.test(ua) || (/Macintosh/i.test(ua) && (navigator.maxTouchPoints || 0) > 1)) return 'iPad 浏览器'
  if (/iPhone/i.test(ua)) return 'iPhone 浏览器'
  if (/Android/i.test(ua)) return /Mobile/i.test(ua) ? 'Android 手机' : 'Android 平板'
  return '手机浏览器'
}

export function LanAccessGate({ children }: { children: ReactNode }) {
  const secretRef = useRef<string | null>(null)
  const initializedRef = useRef(false)
  const origin = typeof window !== 'undefined' ? window.location.origin : ''

  // 首帧绘制前提取并擦除 #lanPair= 或 ?lanPair=，防止泄露进浏览器历史记录
  useLayoutEffect(() => {
    if (initializedRef.current) return
    initializedRef.current = true
    const hashParams = new URLSearchParams(window.location.hash.slice(1))
    const queryParams = new URLSearchParams(window.location.search)
    const found = hashParams.get('lanPair') ?? queryParams.get('lanPair')
    secretRef.current = found
    if (found) {
      hashParams.delete('lanPair')
      queryParams.delete('lanPair')
      const nextSearch = queryParams.toString()
      const nextHash = hashParams.toString()
      const cleanUrl =
        window.location.pathname +
        (nextSearch ? `?${nextSearch}` : '') +
        (nextHash ? `#${nextHash}` : '')
      window.history.replaceState(null, '', cleanUrl)
    }
  }, [])

  const [state, setState] = useState<GateState>('loading')
  const [name, setName] = useState<string>(defaultDeviceName)
  const [claim, setClaim] = useState<{ id: string; claimSecret: string } | null>(null)
  const [errDetail, setErrDetail] = useState<string | null>(null)
  const activeTokenRef = useRef<string | null>(null)

  // 启动检查当前浏览器是否已持有该电脑的有效局域网设备令牌
  useEffect(() => {
    let active = true
    const stored = readStoredH5Connection()
    const token = stored.serverUrl === origin ? stored.token : null
    if (!token) {
      setState(secretRef.current ? 'pair' : 'unpaired')
      return () => {
        active = false
      }
    }
    lanPairApi
      .session(origin, token)
      .then(res => {
        if (!active) return
        if (res.authenticated) {
          activeTokenRef.current = token
          rememberVerifiedH5Connection(origin, token)
          setState('ready')
        } else {
          clearStoredH5Connection()
          setState(secretRef.current ? 'pair' : 'unpaired')
        }
      })
      .catch(() => {
        if (!active) return
        setErrDetail('无法连接到电脑端，请确认手机与电脑处于同一 Wi-Fi 且 Mutark 正在运行。')
        setState('error')
      })
    return () => {
      active = false
    }
  }, [origin])

  // 等待桌面批准：每 1.5s 轮询 claim
  useEffect(() => {
    if (!claim || state !== 'pending') return
    let active = true
    let timer: ReturnType<typeof setTimeout> | undefined
    const poll = async () => {
      try {
        const res = await lanPairApi.claim(origin, claim.id, claim.claimSecret, detectClientOsHint())
        if (!active) return
        if (res.status === 'approved') {
          activeTokenRef.current = res.token
          rememberVerifiedH5Connection(origin, res.token)
          setClaim(null)
          setState('ready')
        } else if (res.status === 'rejected') {
          setClaim(null)
          setErrDetail('电脑端拒绝了这次配对请求，请重新生成局域网二维码。')
          setState('unpaired')
        } else {
          timer = setTimeout(() => void poll(), 1500)
        }
      } catch (err) {
        if (!active) return
        if (err instanceof RemoteApiError && err.status === 401) {
          setClaim(null)
          setErrDetail('配对请求已过期，请在电脑端重新生成局域网二维码。')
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
  }, [claim, origin, state])

  // 已就绪态：30s 定时 + 切回前台巡检，电脑撤销设备后立即失效
  useEffect(() => {
    if (state !== 'ready') return
    secretRef.current = null
    let active = true
    const check = () => {
      if (document.visibilityState === 'hidden') return
      const token = activeTokenRef.current ?? readStoredH5Connection().token
      if (!token) {
        setState('unpaired')
        return
      }
      void lanPairApi
        .session(origin, token)
        .then(res => {
          if (active && !res.authenticated) {
            clearStoredH5Connection()
            activeTokenRef.current = null
            setErrDetail('这台手机的局域网授权已被电脑端撤销或已过期，请重新扫码配对。')
            setState('unpaired')
          }
        })
        .catch(() => {
          /* 短暂断网由 WS 重连与连接提示横幅接管，不误踢 */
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
  }, [origin, state])

  const handlePair = async () => {
    if (!secretRef.current || !name.trim()) return
    setState('loading')
    setErrDetail(null)
    try {
      const result = await lanPairApi.pair(origin, secretRef.current, name.trim(), detectClientOsHint())
      secretRef.current = null
      setClaim(result)
      setState('pending')
    } catch (err) {
      if (err instanceof RemoteApiError && err.status === 401) {
        secretRef.current = null
        setClaim(null)
        setErrDetail('局域网配对二维码已过期或已被使用，请在电脑端点击「刷新配对二维码」。')
        setState('unpaired')
      } else {
        setErrDetail((err as Error).message || '提交配对请求失败')
        setState('error')
      }
    }
  }

  const handleRetry = async () => {
    setState('loading')
    setErrDetail(null)
    const stored = readStoredH5Connection()
    const token = stored.serverUrl === origin ? stored.token : null
    try {
      if (token) {
        const res = await lanPairApi.session(origin, token)
        if (res.authenticated) {
          activeTokenRef.current = token
          rememberVerifiedH5Connection(origin, token)
          setClaim(null)
          setState('ready')
          return
        }
        clearStoredH5Connection()
      }
      if (claim) setState('pending')
      else setState(secretRef.current ? 'pair' : 'unpaired')
    } catch {
      setErrDetail('仍无法连接到电脑端，请检查 Wi-Fi 状态。')
      setState('error')
    }
  }

  if (state === 'ready') return <>{children}</>

  if (state === 'manual') {
    return (
      <H5ConnectionView
        initialServerUrl={origin}
        error={errDetail}
        onConnected={conn => {
          activeTokenRef.current = conn.token
          rememberVerifiedH5Connection(conn.baseUrl, conn.token)
          setState('ready')
        }}
      />
    )
  }

  const isWaiting = state === 'loading' || state === 'pending'
  const statusText =
    state === 'pair'
      ? '为这台手机浏览器命名，提交后请在电脑「手机连接 → 同一 Wi-Fi」点击「允许配对」。'
      : state === 'pending'
        ? '请在电脑端的 Mutark「手机连接 → 同一 Wi-Fi」核对并点击「允许配对」，批准后会自动进入。'
        : state === 'error'
          ? errDetail || '连接或配对请求失败，请检查 Wi-Fi 后重试。'
          : state === 'unpaired'
            ? errDetail || '请在电脑「设置 → 手机连接 → 同一 Wi-Fi」生成配对二维码后重新扫码。'
            : '正在检查局域网配对状态…'

  return (
    <main className="m-gate-shell">
      <div className="m-gate-card">
        <div className="m-gate-brand">
          <img className={`m-gate-logo ${state === 'pending' ? 'pulsing' : ''}`} src="./icon-256.png" alt="Mutark" />
          <h1>{state === 'pending' ? '去电脑上批准这台手机' : 'Mutark 同一 Wi-Fi 配对'}</h1>
        </div>

        <div
          className={`m-gate-status ${state === 'error' ? 'err' : state === 'pending' ? 'pending' : ''}`}
          role={state === 'error' ? 'alert' : 'status'}
        >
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

        {(state === 'unpaired' || state === 'error') && (
          <button
            type="button"
            className="m-btn secondary lg"
            onClick={() => setState('manual')}
          >
            手动输入访问令牌
          </button>
        )}
      </div>
    </main>
  )
}
