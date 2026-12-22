import React from 'react'
import { createRoot } from 'react-dom/client'
import { App } from './App'
import { ErrorBoundary } from './components/ErrorBoundary'
import { readStoredTheme } from './hooks/useTheme'
import './styles.css'
import './team-page.css'

// 首帧前先把主题写到 <html>，避免深色用户启动时闪一下浅色
;(() => {
  const choice = readStoredTheme()
  const dark =
    choice === 'dark' ||
    (choice === 'system' && !!window.matchMedia?.('(prefers-color-scheme: dark)').matches)
  document.documentElement.setAttribute('data-theme', dark ? 'dark' : 'light')
})()

const root = createRoot(document.getElementById('root')!)
root.render(
  <React.StrictMode>
    <ErrorBoundary>
      <App />
    </ErrorBoundary>
  </React.StrictMode>,
)
