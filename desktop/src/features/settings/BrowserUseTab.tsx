/**
 * BrowserUseTab —— 设置页「浏览器操控」面板
 *
 * 基于本机 Edge / Chrome 原生 CDP，允许配置：
 *   - 总开关（默认关闭）
 *   - 交互操作前是否请求用户审批
 *   - 无头模式 / 可见窗口模式
 *   - 浏览器路径（自动探测）与 CDP 调试端口
 *   - 视口尺寸预设
 *   - 域名白名单 / 黑名单
 *   - 一键测试启动/连接与关闭托管实例
 */

import { useEffect, useState } from 'react'
import {
  closeBrowserUseInstance,
  testBrowserUseLaunch,
  type BrowserUseConfig,
} from '../../api/client'
import { useBrowserUseStore } from '../../stores/browserUseStore'

const VIEWPORTS = [
  { label: '1280×720', w: 1280, h: 720 },
  { label: '1280×800', w: 1280, h: 800 },
  { label: '1440×900', w: 1440, h: 900 },
  { label: '1920×1080', w: 1920, h: 1080 },
]

function ToggleRow({
  title,
  description,
  checked,
  disabled,
  onChange,
}: {
  title: string
  description: string
  checked: boolean
  disabled?: boolean
  onChange: (next: boolean) => void
}) {
  return (
    <div className={`cu-row ${disabled ? 'disabled' : ''}`}>
      <div className="cu-row-main">
        <div className="cu-row-title">{title}</div>
        <div className="cu-row-desc">{description}</div>
      </div>
      <label className="skill-toggle">
        <input
          type="checkbox"
          checked={checked}
          disabled={disabled}
          onChange={e => onChange(e.target.checked)}
        />
        <span className="skill-toggle-track">
          <span className="skill-toggle-thumb" />
        </span>
      </label>
    </div>
  )
}

export function BrowserUseTab({ baseUrl }: { baseUrl: string }) {
  const { config, detectedBrowser, running, tabCount, loading, saving, error, load, reload, update } = useBrowserUseStore()
  const [exePath, setExePath] = useState('')
  const [portText, setPortText] = useState('9222')
  const [allowedText, setAllowedText] = useState('')
  const [blockedText, setBlockedText] = useState('')
  const [testBusy, setTestBusy] = useState(false)
  const [testResult, setTestResult] = useState<{ ok: boolean; text: string; dataUrl?: string } | null>(null)

  useEffect(() => {
    void load(baseUrl)
  }, [baseUrl, load])

  useEffect(() => {
    setExePath(config.executablePath)
    setPortText(String(config.debugPort))
    setAllowedText(config.allowedDomains.join(', '))
    setBlockedText(config.blockedDomains.join(', '))
  }, [config])

  const patch = (p: Partial<BrowserUseConfig>) => {
    void update(p, baseUrl).catch(() => {})
  }

  const parseDomains = (text: string) =>
    text
      .split(/[,，\n]/)
      .map(s => s.trim().toLowerCase())
      .filter(Boolean)

  const savePort = () => {
    const n = Number(portText)
    if (Number.isFinite(n) && n >= 1024 && n <= 65535) {
      patch({ debugPort: Math.round(n) })
    } else {
      setPortText(String(config.debugPort))
    }
  }

  const runTest = async () => {
    if (!baseUrl) return
    setTestBusy(true)
    setTestResult(null)
    try {
      const res = await testBrowserUseLaunch(baseUrl)
      if (!res.ok) {
        setTestResult({ ok: false, text: res.error || '启动/连接浏览器失败' })
      } else {
        setTestResult({
          ok: true,
          text: `连接成功：当前共 ${res.tabCount ?? 0} 个页面标签`,
          dataUrl: res.dataUrl,
        })
        void reload(baseUrl)
      }
    } catch (e) {
      setTestResult({ ok: false, text: (e as Error).message })
    } finally {
      setTestBusy(false)
    }
  }

  const runClose = async () => {
    if (!baseUrl) return
    try {
      const res = await closeBrowserUseInstance(baseUrl)
      setTestResult({
        ok: true,
        text: res.closed ? '已关闭 Mutark 托管的浏览器实例' : '当前没有托管运行中的浏览器实例',
      })
      void reload(baseUrl)
    } catch (e) {
      setTestResult({ ok: false, text: (e as Error).message })
    }
  }

  return (
    <section className="settings-section cu-section">
      <div className="skill-header">
        <div>
          <h3>浏览器操控</h3>
          <p className="provider-desc">
            通过本机 Edge / Chrome 原生 CDP 操控网页（打开网址、读取正文、点击、输入、执行脚本与网页截屏）。也可在输入框左下角 + 菜单快速开关。
          </p>
        </div>
        <button className="settings-btn" onClick={() => void reload(baseUrl)} disabled={loading || !baseUrl}>
          {loading ? '…' : '↻ 刷新'}
        </button>
      </div>

      {error && <div className="settings-probe err">✗ {error}</div>}

      <div className="cu-card">
        <ToggleRow
          title="启用浏览器操控"
          description={
            detectedBrowser
              ? `已探测到浏览器：${detectedBrowser}`
              : '未自动探测到 Edge/Chrome，请在下方手动指定路径'
          }
          checked={config.enabled}
          disabled={saving || !baseUrl}
          onChange={v => patch({ enabled: v })}
        />
        <ToggleRow
          title="交互操作前请求确认"
          description="开启后，打开网址、点击、输入与执行 JS 前都会弹出权限审批（推荐保持开启）"
          checked={config.requireApproval}
          disabled={saving || !baseUrl}
          onChange={v => patch({ requireApproval: v })}
        />
        <ToggleRow
          title="无头模式（后台运行）"
          description="开启时不弹出可见浏览器窗口；关闭时可直观看到页面操作并随时手动接管"
          checked={config.headless}
          disabled={saving || !baseUrl}
          onChange={v => patch({ headless: v })}
        />
      </div>

      <div className="cu-group-title">浏览器连接与视口</div>
      <div className="cu-card cu-card-pad">
        <div className="cu-field">
          <div className="cu-row-title">浏览器可执行文件路径</div>
          <div className="cu-row-desc">留空时自动探测本机 Microsoft Edge 或 Google Chrome</div>
          <div className="cu-blocked-row">
            <input
              type="text"
              value={exePath}
              onChange={e => setExePath(e.target.value)}
              onBlur={() => patch({ executablePath: exePath.trim() })}
              placeholder={detectedBrowser || '自动探测 Edge / Chrome'}
              disabled={saving || !baseUrl}
            />
            <button
              type="button"
              className="settings-btn"
              onClick={() => patch({ executablePath: exePath.trim() })}
              disabled={saving || !baseUrl}
            >
              保存
            </button>
          </div>
        </div>

        <div className="cu-field">
          <div className="cu-row-title">CDP 调试端口</div>
          <div className="cu-row-desc">默认 9222；若本机已有开启该端口的浏览器实例，将优先复用</div>
          <div className="cu-blocked-row">
            <input
              type="number"
              min={1024}
              max={65535}
              value={portText}
              onChange={e => setPortText(e.target.value)}
              onBlur={savePort}
              style={{ maxWidth: 160 }}
              disabled={saving || !baseUrl}
            />
            <button type="button" className="settings-btn" onClick={savePort} disabled={saving || !baseUrl}>
              应用
            </button>
          </div>
        </div>

        <div className="cu-field">
          <div className="cu-row-title">默认视口尺寸</div>
          <div className="cu-res-pills">
            {VIEWPORTS.map(vp => {
              const active = config.viewportWidth === vp.w && config.viewportHeight === vp.h
              return (
                <button
                  key={vp.label}
                  type="button"
                  className={`cu-res-pill ${active ? 'active' : ''}`}
                  disabled={saving || !baseUrl}
                  onClick={() => patch({ viewportWidth: vp.w, viewportHeight: vp.h })}
                >
                  {vp.label}
                </button>
              )
            })}
          </div>
        </div>
      </div>

      <div className="cu-group-title">域名安全规则</div>
      <div className="cu-card cu-card-pad">
        <div className="cu-field">
          <div className="cu-row-title">域名白名单（可选）</div>
          <div className="cu-row-desc">留空表示允许所有 http/https 域名；填写后仅允许访问这些域名及其子域名</div>
          <div className="cu-blocked-row">
            <input
              type="text"
              value={allowedText}
              onChange={e => setAllowedText(e.target.value)}
              onBlur={() => patch({ allowedDomains: parseDomains(allowedText) })}
              placeholder="例如：github.com, docs.example.com"
              disabled={saving || !baseUrl}
            />
            <button
              type="button"
              className="settings-btn"
              onClick={() => patch({ allowedDomains: parseDomains(allowedText) })}
              disabled={saving || !baseUrl}
            >
              保存
            </button>
          </div>
        </div>

        <div className="cu-field">
          <div className="cu-row-title">域名黑名单</div>
          <div className="cu-row-desc">禁止访问的域名（逗号分隔，自动匹配子域名）</div>
          <div className="cu-blocked-row">
            <input
              type="text"
              value={blockedText}
              onChange={e => setBlockedText(e.target.value)}
              onBlur={() => patch({ blockedDomains: parseDomains(blockedText) })}
              placeholder="例如：bank.example.com"
              disabled={saving || !baseUrl}
            />
            <button
              type="button"
              className="settings-btn"
              onClick={() => patch({ blockedDomains: parseDomains(blockedText) })}
              disabled={saving || !baseUrl}
            >
              保存
            </button>
          </div>
        </div>
      </div>

      <div className="cu-group-title">连接测试</div>
      <div className="cu-card cu-card-pad">
        <div className="cu-test-bar">
          <span className="cu-row-desc">
            当前状态：{running ? `运行中（${tabCount} 个标签页）` : '未启动'}
          </span>
          <div style={{ display: 'flex', gap: 8 }}>
            {running && (
              <button type="button" className="settings-btn" onClick={() => void runClose()} disabled={!baseUrl}>
                关闭实例
              </button>
            )}
            <button
              type="button"
              className="settings-btn primary"
              disabled={testBusy || !baseUrl}
              onClick={() => void runTest()}
            >
              {testBusy ? '连接中…' : '测试启动 / 连接'}
            </button>
          </div>
        </div>
        {testResult && (
          <div className={`settings-probe ${testResult.ok ? 'ok' : 'err'}`}>
            {testResult.ok ? '✓ ' : '✗ '}
            {testResult.text}
          </div>
        )}
        {testResult?.dataUrl && (
          <div className="cu-shot-preview">
            <img src={testResult.dataUrl} alt="浏览器当前页面预览" />
          </div>
        )}
      </div>
    </section>
  )
}
