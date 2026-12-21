/**
 * ComputerUseTab —— 设置页「操作电脑」面板
 *
 * 允许用户在设置里配置内置 Computer Use 能力：
 *   - 总开关（默认关闭）
 *   - 执行前是否要求用户确认审批
 *   - 细分权限：截屏 / 鼠标 / 键盘 / 剪贴板
 *   - 截屏最大宽度
 *   - 窗口标题安全黑名单（防误操作密码管理器/银行等敏感窗口）
 *   - 一键测试截屏并预览
 */

import { useEffect, useState } from 'react'
import { testComputerUseScreenshot, type ComputerUseConfig } from '../../api/client'
import { useComputerUseStore } from '../../stores/computerUseStore'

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

export function ComputerUseTab({ baseUrl }: { baseUrl: string }) {
  const { config, platform, supported, loading, saving, error, load, reload, update } = useComputerUseStore()
  const [blockedText, setBlockedText] = useState('')
  const [testBusy, setTestBusy] = useState(false)
  const [testResult, setTestResult] = useState<{ ok: boolean; text: string; dataUrl?: string } | null>(null)

  useEffect(() => {
    void load(baseUrl)
  }, [baseUrl, load])

  useEffect(() => {
    setBlockedText(config.blockedTitlePatterns.join(', '))
  }, [config.blockedTitlePatterns])

  const patch = (p: Partial<ComputerUseConfig>) => {
    void update(p, baseUrl).catch(() => {})
  }

  const saveBlocked = () => {
    const list = blockedText
      .split(/[,，\n]/)
      .map(s => s.trim())
      .filter(Boolean)
    patch({ blockedTitlePatterns: list })
  }

  const runTest = async () => {
    if (!baseUrl) return
    setTestBusy(true)
    setTestResult(null)
    try {
      const res = await testComputerUseScreenshot(baseUrl)
      if (!res.ok) {
        setTestResult({ ok: false, text: res.error || '截屏测试失败' })
      } else {
        setTestResult({
          ok: true,
          text: `截屏成功：原分辨率 ${res.screenWidth}×${res.screenHeight}，返回 ${res.width}×${res.height}`,
          dataUrl: res.dataUrl,
        })
      }
    } catch (e) {
      setTestResult({ ok: false, text: (e as Error).message })
    } finally {
      setTestBusy(false)
    }
  }

  return (
    <section className="settings-section cu-section">
      <div className="skill-header">
        <div>
          <h3>操作电脑</h3>
          <p className="provider-desc">
            让主 Agent 可以查看屏幕并操作鼠标和键盘（子 Agent 默认禁止操控桌面，避免光标冲突）。也可在输入框左下角 + 菜单快速开关。
          </p>
        </div>
        <button className="settings-btn" onClick={() => void reload(baseUrl)} disabled={loading || !baseUrl}>
          {loading ? '…' : '↻ 刷新'}
        </button>
      </div>

      {!supported && (
        <div className="settings-probe err">
          当前平台（{platform || '未知'}）暂不支持内置操作电脑，目前仅支持 Windows 原生桌面控制。
        </div>
      )}

      {error && <div className="settings-probe err">✗ {error}</div>}

      <div className="cu-card">
        <ToggleRow
          title="启用操作电脑"
          description={supported ? 'Windows 原生支持（截屏、点击、拖拽、滚轮、Unicode 输入与快捷键）' : '当前平台不支持'}
          checked={config.enabled}
          disabled={!supported || saving || !baseUrl}
          onChange={v => patch({ enabled: v })}
        />
        <ToggleRow
          title="每次操作前请求确认"
          description="开启后，模型每次执行桌面操控前都会弹出权限审批（推荐保持开启）"
          checked={config.requireApproval}
          disabled={!supported || saving || !baseUrl}
          onChange={v => patch({ requireApproval: v })}
        />
      </div>

      <div className="cu-group-title">允许的操作能力</div>
      <div className="cu-card">
        <ToggleRow
          title="允许截屏"
          description="截取主屏幕并作为图片传给多模态模型"
          checked={config.allowScreenshot}
          disabled={!supported || saving || !baseUrl}
          onChange={v => patch({ allowScreenshot: v })}
        />
        <ToggleRow
          title="允许鼠标操作"
          description="移动光标、左键/右键点击、双击、拖拽与滚轮滚动"
          checked={config.allowMouse}
          disabled={!supported || saving || !baseUrl}
          onChange={v => patch({ allowMouse: v })}
        />
        <ToggleRow
          title="允许键盘输入"
          description="输入中英文文本及发送组合快捷键（如 Ctrl+C、Alt+Tab）"
          checked={config.allowKeyboard}
          disabled={!supported || saving || !baseUrl}
          onChange={v => patch({ allowKeyboard: v })}
        />
        <ToggleRow
          title="允许剪贴板访问（预留）"
          description="默认关闭，后续扩展剪贴板读写工具时生效"
          checked={config.allowClipboard}
          disabled={!supported || saving || !baseUrl}
          onChange={v => patch({ allowClipboard: v })}
        />
      </div>

      <div className="cu-group-title">安全与画质</div>
      <div className="cu-card cu-card-pad">
        <div className="cu-field">
          <div className="cu-row-title">截屏最大宽度</div>
          <div className="cu-row-desc">等比缩放超宽屏幕截图以降低 token 消耗与延迟</div>
          <div className="cu-res-pills">
            {[1024, 1280, 1440, 1920, 2560].map(w => (
              <button
                key={w}
                type="button"
                className={`cu-res-pill ${config.maxScreenshotWidth === w ? 'active' : ''}`}
                disabled={!supported || saving || !baseUrl}
                onClick={() => patch({ maxScreenshotWidth: w })}
              >
                {w}px
              </button>
            ))}
          </div>
        </div>

        <div className="cu-field">
          <div className="cu-row-title">窗口标题黑名单</div>
          <div className="cu-row-desc">前景窗口标题包含以下任意关键字时自动阻止鼠标/键盘操作（逗号分隔，不区分大小写）</div>
          <div className="cu-blocked-row">
            <input
              type="text"
              value={blockedText}
              onChange={e => setBlockedText(e.target.value)}
              onBlur={saveBlocked}
              placeholder="例如：1Password, Bitwarden, 银行, 密码"
              disabled={!supported || saving || !baseUrl}
            />
            <button
              type="button"
              className="settings-btn"
              onClick={saveBlocked}
              disabled={!supported || saving || !baseUrl}
            >
              保存
            </button>
          </div>
        </div>
      </div>

      <div className="cu-group-title">能力测试</div>
      <div className="cu-card cu-card-pad">
        <div className="cu-test-bar">
          <span className="cu-row-desc">验证当前环境是否能正常截取主屏幕（不会修改你的桌面）</span>
          <button
            type="button"
            className="settings-btn primary"
            disabled={!supported || testBusy || !baseUrl}
            onClick={() => void runTest()}
          >
            {testBusy ? '截屏中…' : '测试截屏'}
          </button>
        </div>
        {testResult && (
          <div className={`settings-probe ${testResult.ok ? 'ok' : 'err'}`}>
            {testResult.ok ? '✓ ' : '✗ '}
            {testResult.text}
          </div>
        )}
        {testResult?.dataUrl && (
          <div className="cu-shot-preview">
            <img src={testResult.dataUrl} alt="桌面截屏预览" />
          </div>
        )}
      </div>
    </section>
  )
}
