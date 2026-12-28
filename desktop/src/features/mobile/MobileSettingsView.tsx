/**
 * 手机端设置页 —— 移植自 cc-haha desktop/src/pages/settings/H5Settings.tsx
 *
 * - 顶部显示当前连接的电脑与「断开连接」（带二次确认）；
 * - 手机端可修改：主题外观、定时任务启停与立即运行；
 * - 底部加锁只读展示「需在电脑上修改」的项（手机连接、供应商密钥、MCP、插件、技能、存储路径、操作电脑、浏览器操控）。
 */

import { useEffect, useState } from 'react'
import { clearStoredH5Connection } from '../../lib/mobileRuntime'
import { useScheduledStore } from '../../stores/scheduledStore'
import { IconClock, IconLock, IconMoon, IconSmartphone, IconSun, IconTablet, IconUnplug } from '../../components/icons'
import type { MobileDeviceKind } from './useMobileShellLayout'

const DESKTOP_ONLY_ITEMS = [
  '手机连接（局域网 / Cloudflare）',
  '模型供应商与 API Key',
  'MCP 服务器配置',
  '技能与插件管理',
  '存储路径与记忆管理',
  '操作电脑（Computer Use）',
  '浏览器操控（Browser Use）',
  '离线语音模型下载',
]

export interface MobileSettingsViewProps {
  baseUrl: string
  mode: 'remote-public' | 'lan-h5' | 'local-dev'
  deviceKind?: MobileDeviceKind
  theme: 'light' | 'dark' | 'system'
  resolvedTheme?: 'light' | 'dark'
  setTheme: (t: 'light' | 'dark' | 'system') => void
}

export function MobileSettingsView({
  baseUrl,
  mode,
  deviceKind = 'phone',
  theme,
  resolvedTheme,
  setTheme,
}: MobileSettingsViewProps) {
  const isTablet = deviceKind === 'tablet'
  const followLabel = isTablet ? '跟随平板' : '跟随手机'
  const [confirmDisconnect, setConfirmDisconnect] = useState(false)
  const tasks = useScheduledStore(s => s.tasks)
  const loadTasks = useScheduledStore(s => s.load)
  const updateTask = useScheduledStore(s => s.update)
  const runNow = useScheduledStore(s => s.runNow)
  const [runningTaskId, setRunningTaskId] = useState<string | null>(null)

  useEffect(() => {
    if (baseUrl) void loadTasks(baseUrl)
  }, [baseUrl, loadTasks])

  const hostLabel = (() => {
    try {
      return new URL(baseUrl).host
    } catch {
      return baseUrl
    }
  })()

  return (
    <div className="m-settings-scroll">
      <div className="m-settings-section">
        <div className="m-settings-label">连接状态</div>
        <div className="m-settings-group">
          <div className="m-settings-row">
            <div>
              <div className="m-settings-row-title">已连接到这台电脑</div>
              <div className="m-settings-row-sub">
                <code>{hostLabel}</code> · {mode === 'remote-public' ? 'Cloudflare 外出连接' : '同一 Wi-Fi 局域网'}
              </div>
            </div>
            {mode === 'lan-h5' && (
              <button
                type="button"
                className="m-btn danger sm"
                onClick={() => setConfirmDisconnect(true)}
              >
                <IconUnplug size={14} />
                断开
              </button>
            )}
          </div>
        </div>
      </div>

      <div className="m-settings-section">
        <div className="m-settings-label">外观主题</div>
        <div className="m-settings-group">
          <div className="m-theme-row">
            <button
              type="button"
              className={`m-theme-opt ${theme === 'system' ? 'active' : ''}`}
              onClick={() => setTheme('system')}
            >
              {isTablet ? <IconTablet size={15} /> : <IconSmartphone size={15} />}
              <span>{followLabel}</span>
            </button>
            <button
              type="button"
              className={`m-theme-opt ${theme === 'light' ? 'active' : ''}`}
              onClick={() => setTheme('light')}
            >
              <IconSun size={15} />
              <span>浅色</span>
            </button>
            <button
              type="button"
              className={`m-theme-opt ${theme === 'dark' ? 'active' : ''}`}
              onClick={() => setTheme('dark')}
            >
              <IconMoon size={15} />
              <span>深色</span>
            </button>
          </div>
          <div className="m-theme-status-note">
            当前生效：{resolvedTheme === 'dark' ? '深色模式' : '浅色模式'}
            {theme === 'system'
              ? isTablet
                ? '（自动与平板系统主题保持一致）'
                : '（自动与手机系统主题保持一致）'
              : '（已手动固定）'}
          </div>
        </div>
      </div>

      <div className="m-settings-section">
        <div className="m-settings-label">
          <IconClock size={13} />
          <span>电脑定时任务（{tasks.length}）</span>
        </div>
        <div className="m-settings-group">
          {tasks.length === 0 ? (
            <div className="m-settings-empty">暂无定时任务（可在电脑端创建）</div>
          ) : (
            tasks.map(task => (
              <div key={task.id} className="m-settings-row">
                <div className="m-settings-task-info">
                  <div className="m-settings-row-title">{task.name}</div>
                  <div className="m-settings-row-sub">
                    <code>{task.cron}</code> · {task.enabled ? '已启用' : '已暂停'}
                  </div>
                </div>
                <div className="m-settings-task-actions">
                  <button
                    type="button"
                    className="m-btn secondary sm"
                    disabled={runningTaskId === task.id}
                    onClick={async () => {
                      setRunningTaskId(task.id)
                      try {
                        await runNow(task.id)
                      } finally {
                        setRunningTaskId(null)
                      }
                    }}
                  >
                    立即运行
                  </button>
                  <input
                    type="checkbox"
                    checked={task.enabled}
                    onChange={e => void updateTask(task.id, { enabled: e.target.checked })}
                  />
                </div>
              </div>
            ))
          )}
        </div>
      </div>

      <div className="m-settings-section">
        <div className="m-settings-label">需在电脑上修改</div>
        <p className="m-settings-hint">这些设置涉及电脑本地权限、密钥或系统集成，仅限在桌面端修改。</p>
        <div className="m-settings-group">
          {DESKTOP_ONLY_ITEMS.map(item => (
            <div key={item} className="m-settings-row locked">
              <span>{item}</span>
              <IconLock size={14} />
            </div>
          ))}
        </div>
      </div>

      {confirmDisconnect && (
        <div className="m-sheet-backdrop" onClick={() => setConfirmDisconnect(false)}>
          <div className="m-sheet" onClick={e => e.stopPropagation()}>
            <div className="m-sheet-handle" />
            <div className="m-sheet-head">
              <h3>断开与这台电脑的连接？</h3>
            </div>
            <div className="m-sheet-body">
              <p className="m-settings-hint">
                这台手机会忘记已保存的服务器地址和访问令牌；电脑上的任务不会被删除。之后可重新扫码连接。
              </p>
              <div className="m-approval-actions-grid" style={{ marginTop: 14 }}>
                <button type="button" className="m-btn secondary lg" onClick={() => setConfirmDisconnect(false)}>
                  取消
                </button>
                <button
                  type="button"
                  className="m-btn danger lg"
                  onClick={() => {
                    clearStoredH5Connection()
                    window.location.reload()
                  }}
                >
                  断开连接
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
