/**
 * ErrorBoundary —— 防止未捕获的渲染异常导致 Electron 窗口直接黑屏
 */

import { Component, type ErrorInfo, type ReactNode } from 'react'
import { reportReactError } from '../lib/diagnosticsCapture'

interface State {
  error: Error | null
}

export class ErrorBoundary extends Component<{ children: ReactNode }, State> {
  state: State = { error: null }

  static getDerivedStateFromError(error: Error): State {
    return { error }
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error('[Mutark UI crash]', error, info.componentStack)
    reportReactError(error, info)
  }

  render() {
    if (!this.state.error) return this.props.children
    return (
      <div
        style={{
          height: '100vh',
          display: 'flex',
          flexDirection: 'column',
          alignItems: 'center',
          justifyContent: 'center',
          gap: 12,
          padding: 24,
          background: 'var(--bg)',
          color: 'var(--text)',
          fontFamily: 'var(--font-body)',
        }}
      >
        <h2 style={{ margin: 0, fontSize: 18 }}>界面发生异常</h2>
        <pre
          style={{
            maxWidth: 680,
            maxHeight: 240,
            overflow: 'auto',
            padding: 12,
            borderRadius: 10,
            border: '1px solid var(--border)',
            background: 'var(--surface)',
            fontSize: 12,
            whiteSpace: 'pre-wrap',
            wordBreak: 'break-word',
          }}
        >
          {this.state.error.message}
        </pre>
        <button
          type="button"
          className="settings-btn primary"
          onClick={() => this.setState({ error: null })}
        >
          尝试恢复界面
        </button>
      </div>
    )
  }
}
