import React, { useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { App } from './App'
import { ErrorBoundary } from './components/ErrorBoundary'
import { H5ConnectionView } from './features/mobile/H5ConnectionView'
import { LanAccessGate } from './features/mobile/LanAccessGate'
import { MobileShell } from './features/mobile/MobileShell'
import { RemoteAccessGate } from './features/mobile/RemoteAccessGate'
import { useMobileShellLayout } from './features/mobile/useMobileShellLayout'
import { readStoredTheme } from './hooks/useTheme'
import {
  bootstrapBrowserConnection,
  H5ConnectionRequiredError,
  isElectronDesktop,
  isLanPairingPath,
  isPublicAccessPath,
  type BrowserBootstrapResult,
} from './lib/mobileRuntime'
import './styles.css'
import './team-page.css'
import './mobile.css'

// 首帧前先把主题写到 <html>，避免深色用户启动时闪一下浅色
;(() => {
  const choice = readStoredTheme()
  const dark =
    choice === 'dark' ||
    (choice === 'system' && !!window.matchMedia?.('(prefers-color-scheme: dark)').matches)
  document.documentElement.setAttribute('data-theme', dark ? 'dark' : 'light')
})()

function BrowserEntry() {
  const layout = useMobileShellLayout(false)
  const [ready, setReady] = useState<BrowserBootstrapResult | null>(null)
  const [connErr, setConnErr] = useState<{ serverUrl: string; message: string } | null>(null)
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    let active = true
    setLoading(true)
    bootstrapBrowserConnection()
      .then(res => {
        if (!active) return
        setConnErr(null)
        setReady(res)
      })
      .catch(err => {
        if (!active) return
        if (err instanceof H5ConnectionRequiredError) {
          setConnErr({ serverUrl: err.serverUrl, message: err.message })
        } else {
          setConnErr({
            serverUrl: window.location.origin,
            message: (err as Error).message || '无法连接到 Mutark 电脑端',
          })
        }
      })
      .finally(() => {
        if (active) setLoading(false)
      })
    return () => {
      active = false
    }
  }, [])

  if (loading) {
    return (
      <main className="m-gate-shell">
        <section className="m-gate-card">
          <div className="m-gate-brand">
            <img className="m-gate-logo" src="./icon-256.png" alt="Mutark" />
            <h1>Mutark</h1>
            <p className="m-gate-sub">正在连接电脑端运行时…</p>
          </div>
          <div className="m-gate-spinner" aria-label="加载中" />
        </section>
      </main>
    )
  }

  if (connErr || !ready) {
    return (
      <H5ConnectionView
        initialServerUrl={connErr?.serverUrl}
        error={connErr?.message}
        onConnected={conn => {
          setConnErr(null)
          setReady({ mode: 'lan-h5', baseUrl: conn.baseUrl, token: conn.token })
        }}
      />
    )
  }

  if (layout !== 'desktop') {
    return (
      <MobileShell
        layout={layout}
        mode={ready.mode}
        baseUrl={ready.baseUrl}
        token={ready.token}
      />
    )
  }

  return <App />
}

function RootEntry() {
  if (isElectronDesktop()) {
    return <App />
  }
  if (isPublicAccessPath()) {
    return (
      <RemoteAccessGate>
        <BrowserEntry />
      </RemoteAccessGate>
    )
  }
  if (isLanPairingPath()) {
    return (
      <LanAccessGate>
        <BrowserEntry />
      </LanAccessGate>
    )
  }
  return <BrowserEntry />
}

const root = createRoot(document.getElementById('root')!)
root.render(
  <React.StrictMode>
    <ErrorBoundary>
      <RootEntry />
    </ErrorBoundary>
  </React.StrictMode>,
)
