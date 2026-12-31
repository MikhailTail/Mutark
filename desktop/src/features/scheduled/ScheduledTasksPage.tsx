/**
 * ScheduledTasksPage —— 定时任务管理页（参考 cc-haha 布局与视觉层次）
 *
 *   顶部：标题「定时任务」+ 简述 + 右侧主按钮「＋ 新建任务」
 *   提示条：桌面端运行期间按计划触发
 *   统计卡：任务总数 / 下次执行 / 执行成功率
 *   列表卡：任务名称 | 执行频率 | 最近结果 | 下次执行 | 操作（启停 / 立即运行 / 编辑 / 删除）
 *   日志卡：最近执行记录（支持直接跳转对应会话查看详情）
 */

import { useEffect, useMemo, useState } from 'react'
import type { ProviderInput, ScheduledTaskItem } from '../../api/client'
import { appConfirm } from '../../lib/appDialog'
import { useScheduledStore } from '../../stores/scheduledStore'
import { IconClock, IconEditPencil, IconFolder, IconPlay, IconPlus, IconTrash } from '../../components/icons'
import {
  buildCronFromParsed,
  describeCronZh,
  formatDurationMs,
  formatNextRunZh,
  parseCronToForm,
  type FrequencyKey,
  type ParsedCron,
} from './cronDescribe'

const DOW_OPTIONS = [
  { v: 1, label: '一' },
  { v: 2, label: '二' },
  { v: 3, label: '三' },
  { v: 4, label: '四' },
  { v: 5, label: '五' },
  { v: 6, label: '六' },
  { v: 0, label: '日' },
]

const PERM_OPTIONS = [
  { value: 'acceptEdits', label: '自动接受编辑' },
  { value: 'default', label: '询问权限' },
  { value: 'plan', label: '计划模式（只读）' },
  { value: 'bypassPermissions', label: '跳过权限（高风险）' },
]

function folderBase(cwd: string): string {
  const parts = cwd.replace(/\\/g, '/').replace(/\/+$/, '').split('/').filter(Boolean)
  return parts[parts.length - 1] || cwd
}

export function ScheduledTasksPage({
  baseUrl,
  defaultCwd,
  defaultProvider,
  modelOptions,
  onOpenSession,
}: {
  baseUrl: string
  defaultCwd: string
  defaultProvider?: ProviderInput
  modelOptions: string[]
  onOpenSession: (sessionId: string) => void
}) {
  const tasks = useScheduledStore(s => s.tasks)
  const logs = useScheduledStore(s => s.logs)
  const loading = useScheduledStore(s => s.loading)
  const error = useScheduledStore(s => s.error)
  const load = useScheduledStore(s => s.load)
  const reload = useScheduledStore(s => s.reload)
  const create = useScheduledStore(s => s.create)
  const update = useScheduledStore(s => s.update)
  const remove = useScheduledStore(s => s.remove)
  const runNow = useScheduledStore(s => s.runNow)

  const [modalOpen, setModalOpen] = useState(false)
  const [editing, setEditing] = useState<ScheduledTaskItem | null>(null)
  const [runningId, setRunningId] = useState<string | null>(null)
  const [notice, setNotice] = useState<{ tone: 'ok' | 'err'; text: string } | null>(null)

  useEffect(() => {
    if (baseUrl) void load(baseUrl)
  }, [baseUrl, load])

  // 定时刷新运行状态
  useEffect(() => {
    if (!baseUrl) return
    const t = setInterval(() => void reload(), 15_000)
    return () => clearInterval(t)
  }, [baseUrl, reload])

  const enabledCount = useMemo(() => tasks.filter(t => t.enabled).length, [tasks])

  const nextTask = useMemo(() => {
    const active = tasks.filter(t => t.enabled && t.nextRunAt)
    active.sort((a, b) => (a.nextRunAt ?? 0) - (b.nextRunAt ?? 0))
    return active[0] ?? null
  }, [tasks])

  const successRate = useMemo(() => {
    const finished = logs.filter(l => l.status === 'success' || l.status === 'failed')
    if (finished.length === 0) return null
    const okCount = finished.filter(l => l.status === 'success').length
    return Math.round((okCount / finished.length) * 1000) / 10
  }, [logs])

  const handleToggle = async (t: ScheduledTaskItem) => {
    try {
      await update(t.id, { enabled: !t.enabled })
    } catch (e) {
      setNotice({ tone: 'err', text: (e as Error).message })
    }
  }

  const handleRun = async (t: ScheduledTaskItem) => {
    setRunningId(t.id)
    setNotice(null)
    try {
      const res = await runNow(t.id, defaultProvider?.apiKey ? defaultProvider : undefined)
      if (res.ok) {
        setNotice({ tone: 'ok', text: `「${t.name}」执行完成` })
      } else {
        setNotice({ tone: 'err', text: res.error || `「${t.name}」执行失败` })
      }
    } catch (e) {
      setNotice({ tone: 'err', text: (e as Error).message })
    } finally {
      setRunningId(null)
    }
  }

  const handleDelete = async (t: ScheduledTaskItem) => {
    if (!(await appConfirm(`确定删除定时任务「${t.name}」及其执行记录吗？`, { title: '删除定时任务', confirmText: '删除', danger: true }))) return
    try {
      await remove(t.id)
      setNotice({ tone: 'ok', text: `已删除「${t.name}」` })
    } catch (e) {
      setNotice({ tone: 'err', text: (e as Error).message })
    }
  }

  return (
    <div className="sched-page">
      <div className="sched-inner">
        <header className="sched-header">
          <div>
            <h1 className="sched-title">定时任务</h1>
            <p className="sched-subtitle">管理自动化例程与后台任务，按 Cron 计划自动创建会话并执行。</p>
          </div>
          <button
            className="sched-primary-btn"
            onClick={() => {
              setEditing(null)
              setModalOpen(true)
            }}
          >
            <IconPlus size={15} />
            <span>新建任务</span>
          </button>
        </header>

        <div className="sched-notice-bar">
          <IconClock size={14} />
          <span>定时任务仅在 Mutark 桌面端运行期间触发；每次执行都会生成独立会话并保存在左侧历史中。</span>
        </div>

        {notice && (
          <div className={`sched-toast ${notice.tone}`}>
            <span>{notice.tone === 'ok' ? '✓' : '✗'} {notice.text}</span>
            <button onClick={() => setNotice(null)}>×</button>
          </div>
        )}

        {error && (
          <div className="sched-toast err">
            <span>✗ 加载失败：{error}</span>
            <button onClick={() => void reload()}>重试</button>
          </div>
        )}

        {/* 3 KPI 统计卡 */}
        <div className="sched-stats">
          <div className="sched-stat-card">
            <div className="sched-stat-label">任务总数</div>
            <div className="sched-stat-value">{tasks.length}</div>
            <div className="sched-stat-meta">已启用 {enabledCount} 个</div>
          </div>
          <div className="sched-stat-card">
            <div className="sched-stat-label">下次执行</div>
            <div className="sched-stat-value sched-stat-text">{nextTask ? nextTask.name : '暂无计划'}</div>
            <div className="sched-stat-meta sched-stat-accent">
              {nextTask ? formatNextRunZh(nextTask.nextRunAt) : '创建并启用任务后显示'}
            </div>
          </div>
          <div className="sched-stat-card">
            <div className="sched-stat-label">执行成功率</div>
            <div className="sched-stat-value">{successRate === null ? '—' : `${successRate}%`}</div>
            <div className="sched-stat-meta">最近 {logs.length} 条记录</div>
          </div>
        </div>

        {/* 任务列表卡片 */}
        <div className="sched-card">
          <div className="sched-table-head">
            <span>任务名称</span>
            <span>执行频率</span>
            <span>最近结果</span>
            <span>下次执行</span>
            <span className="sched-col-actions">操作</span>
          </div>

          {tasks.length === 0 ? (
            <div className="sched-empty">
              <div className="sched-empty-icon">
                <IconClock size={22} />
              </div>
              <div className="sched-empty-title">{loading ? '正在加载定时任务…' : '还没有定时任务'}</div>
              <div className="sched-empty-desc">
                创建一个每日摘要、代码检查、报表生成或文件整理任务，让 Mutark 自动按时完成。
              </div>
              <button
                className="sched-secondary-btn"
                onClick={() => {
                  setEditing(null)
                  setModalOpen(true)
                }}
              >
                <IconPlus size={14} />
                <span>创建第一个任务</span>
              </button>
            </div>
          ) : (
            <div className="sched-rows">
              {tasks.map(t => {
                const isRunning = runningId === t.id || t.lastStatus === 'running'
                return (
                  <div key={t.id} className={`sched-row ${t.enabled ? '' : 'paused'}`}>
                    <div className="sched-task-info">
                      <div className="sched-task-icon">
                        <IconClock size={15} />
                      </div>
                      <div className="sched-task-main">
                        <div className="sched-task-name">{t.name}</div>
                        <div className="sched-task-sub" title={t.cwd}>
                          <IconFolder size={12} />
                          <span>{folderBase(t.cwd)}</span>
                          <span className="sched-dot">·</span>
                          <span className="sched-prompt-preview" title={t.prompt}>{t.prompt}</span>
                        </div>
                      </div>
                    </div>

                    <div className="sched-cell">
                      <span className="sched-freq-pill" title={t.cron}>{describeCronZh(t.cron)}</span>
                    </div>

                    <div className="sched-cell">
                      {isRunning ? (
                        <span className="sched-status running">执行中…</span>
                      ) : t.lastStatus === 'success' ? (
                        <span className="sched-status ok">● 成功</span>
                      ) : t.lastStatus === 'failed' ? (
                        <span className="sched-status err" title={t.lastError}>● 失败</span>
                      ) : (
                        <span className="sched-status none">未运行</span>
                      )}
                    </div>

                    <div className="sched-cell sched-next-cell">
                      {t.enabled ? formatNextRunZh(t.nextRunAt) : '已暂停'}
                    </div>

                    <div className="sched-cell sched-col-actions">
                      <label className="skill-toggle" title={t.enabled ? '暂停' : '启用'}>
                        <input type="checkbox" checked={t.enabled} onChange={() => void handleToggle(t)} />
                        <span className="skill-toggle-track"><span className="skill-toggle-thumb" /></span>
                      </label>
                      <button
                        className="sched-icon-btn"
                        title="立即运行一次"
                        disabled={isRunning}
                        onClick={() => void handleRun(t)}
                      >
                        <IconPlay size={14} />
                      </button>
                      <button
                        className="sched-icon-btn"
                        title="编辑任务"
                        onClick={() => {
                          setEditing(t)
                          setModalOpen(true)
                        }}
                      >
                        <IconEditPencil size={14} />
                      </button>
                      <button
                        className="sched-icon-btn danger"
                        title="删除任务"
                        onClick={() => void handleDelete(t)}
                      >
                        <IconTrash size={14} />
                      </button>
                    </div>
                  </div>
                )
              })}
            </div>
          )}
        </div>

        {/* 最近执行记录 */}
        {logs.length > 0 && (
          <div className="sched-logs">
            <div className="sched-section-head">最近执行记录</div>
            <div className="sched-card">
              {logs.slice(0, 12).map(log => (
                <div key={log.id} className="sched-log-row">
                  <span className={`sched-status ${log.status === 'success' ? 'ok' : log.status === 'failed' ? 'err' : 'running'}`}>
                    {log.status === 'success' ? '● 成功' : log.status === 'failed' ? '● 失败' : '● 执行中'}
                  </span>
                  <span className="sched-log-name">{log.taskName}</span>
                  <span className="sched-log-trigger">{log.trigger === 'manual' ? '手动' : '定时'}</span>
                  <span className="sched-log-time">
                    {formatNextRunZh(log.startedAt)}
                    {log.durationMs != null ? ` · ${formatDurationMs(log.durationMs)}` : ''}
                  </span>
                  {log.error && <span className="sched-log-err" title={log.error}>{log.error}</span>}
                  {log.sessionId && (
                    <button className="sched-link-btn" onClick={() => onOpenSession(log.sessionId!)}>
                      查看会话
                    </button>
                  )}
                </div>
              ))}
            </div>
          </div>
        )}
      </div>

      {modalOpen && (
        <ScheduledTaskModal
          initial={editing}
          defaultCwd={defaultCwd}
          defaultProvider={defaultProvider}
          modelOptions={modelOptions}
          onClose={() => {
            setModalOpen(false)
            setEditing(null)
          }}
          onSave={async payload => {
            if (editing) {
              await update(editing.id, payload)
              setNotice({ tone: 'ok', text: `已更新「${payload.name}」` })
            } else {
              await create(payload)
              setNotice({ tone: 'ok', text: `已创建「${payload.name}」` })
            }
            setModalOpen(false)
            setEditing(null)
          }}
        />
      )}
    </div>
  )
}

function ScheduledTaskModal({
  initial,
  defaultCwd,
  defaultProvider,
  modelOptions,
  onClose,
  onSave,
}: {
  initial: ScheduledTaskItem | null
  defaultCwd: string
  defaultProvider?: ProviderInput
  modelOptions: string[]
  onClose: () => void
  onSave: (payload: {
    name: string
    prompt: string
    cron: string
    cwd: string
    permissionMode: string
    model?: string
    provider?: ProviderInput
    enabled: boolean
  }) => Promise<void>
}) {
  const [name, setName] = useState(initial?.name ?? '')
  const [prompt, setPrompt] = useState(initial?.prompt ?? '')
  const [cwd, setCwd] = useState(initial?.cwd ?? defaultCwd)
  const [permissionMode, setPermissionMode] = useState(initial?.permissionMode ?? 'acceptEdits')
  const [model, setModel] = useState(initial?.model ?? defaultProvider?.defaultModel ?? '')
  const [enabled, setEnabled] = useState(initial?.enabled ?? true)
  const [parsed, setParsed] = useState<ParsedCron>(() => parseCronToForm(initial?.cron ?? '0 9 * * *'))
  const [saving, setSaving] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  const cronExpr = buildCronFromParsed(parsed)

  const submit = async () => {
    setErr(null)
    if (!name.trim()) {
      setErr('请输入任务名称')
      return
    }
    if (!prompt.trim()) {
      setErr('请输入要执行的任务提示词')
      return
    }
    setSaving(true)
    try {
      await onSave({
        name: name.trim(),
        prompt: prompt.trim(),
        cron: cronExpr,
        cwd: cwd.trim() || defaultCwd,
        permissionMode,
        model: model.trim() || undefined,
        provider: defaultProvider?.apiKey ? defaultProvider : undefined,
        enabled,
      })
    } catch (e) {
      setErr((e as Error).message)
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="sched-modal-backdrop" onMouseDown={onClose}>
      <div className="sched-modal" onMouseDown={e => e.stopPropagation()}>
        <div className="sched-modal-head">
          <h3>{initial ? '编辑定时任务' : '新建定时任务'}</h3>
          <button className="sched-close-btn" onClick={onClose}>×</button>
        </div>

        <div className="sched-modal-body">
          <label className="sched-field">
            <span>任务名称</span>
            <input
              value={name}
              onChange={e => setName(e.target.value)}
              placeholder="例如：每日仓库巡检 / 早报生成"
              autoFocus
            />
          </label>

          <label className="sched-field">
            <span>任务提示词</span>
            <textarea
              rows={4}
              value={prompt}
              onChange={e => setPrompt(e.target.value)}
              placeholder="描述每次触发时希望 Mutark 完成的具体任务…"
            />
          </label>

          <div className="sched-field-row">
            <label className="sched-field">
              <span>执行频率</span>
              <select
                value={parsed.frequency}
                onChange={e => setParsed(p => ({ ...p, frequency: e.target.value as FrequencyKey }))}
              >
                <option value="daily">每天</option>
                <option value="weekdays">工作日（周一至周五）</option>
                <option value="specificDays">每周指定日</option>
                <option value="monthly">每月指定日</option>
                <option value="everyNHours">每隔 N 小时</option>
                <option value="everyNMinutes">每隔 N 分钟</option>
                <option value="customCron">自定义 Cron</option>
              </select>
            </label>

            {(parsed.frequency === 'daily' ||
              parsed.frequency === 'weekdays' ||
              parsed.frequency === 'specificDays' ||
              parsed.frequency === 'monthly') && (
              <label className="sched-field">
                <span>执行时间</span>
                <input
                  type="time"
                  value={parsed.time}
                  onChange={e => setParsed(p => ({ ...p, time: e.target.value }))}
                />
              </label>
            )}

            {parsed.frequency === 'everyNMinutes' && (
              <label className="sched-field">
                <span>间隔（分钟）</span>
                <input
                  type="number"
                  min={1}
                  max={59}
                  value={parsed.minuteInterval}
                  onChange={e => setParsed(p => ({ ...p, minuteInterval: Number(e.target.value) }))}
                />
              </label>
            )}

            {parsed.frequency === 'everyNHours' && (
              <label className="sched-field">
                <span>间隔（小时）</span>
                <input
                  type="number"
                  min={1}
                  max={23}
                  value={parsed.hourInterval}
                  onChange={e => setParsed(p => ({ ...p, hourInterval: Number(e.target.value) }))}
                />
              </label>
            )}

            {parsed.frequency === 'monthly' && (
              <label className="sched-field">
                <span>每月几号</span>
                <input
                  type="number"
                  min={1}
                  max={31}
                  value={parsed.monthDay}
                  onChange={e => setParsed(p => ({ ...p, monthDay: Number(e.target.value) }))}
                />
              </label>
            )}
          </div>

          {parsed.frequency === 'specificDays' && (
            <div className="sched-dow-picker">
              {DOW_OPTIONS.map(d => {
                const active = parsed.selectedDays.includes(d.v)
                return (
                  <button
                    key={d.v}
                    type="button"
                    className={`sched-dow-btn ${active ? 'active' : ''}`}
                    onClick={() =>
                      setParsed(p => {
                        const set = new Set(p.selectedDays)
                        if (set.has(d.v) && set.size > 1) set.delete(d.v)
                        else set.add(d.v)
                        return { ...p, selectedDays: [...set] }
                      })
                    }
                  >
                    {d.label}
                  </button>
                )
              })}
            </div>
          )}

          {parsed.frequency === 'customCron' && (
            <label className="sched-field">
              <span>5 字段 Cron 表达式</span>
              <input
                value={parsed.customCron}
                onChange={e => setParsed(p => ({ ...p, customCron: e.target.value }))}
                placeholder="0 9 * * 1-5"
              />
            </label>
          )}

          <div className="sched-cron-preview">
            计划预览：<strong>{describeCronZh(cronExpr)}</strong>（<code>{cronExpr}</code>）
          </div>

          <label className="sched-field">
            <span>工作目录</span>
            <input value={cwd} onChange={e => setCwd(e.target.value)} placeholder="项目文件夹绝对路径" />
          </label>

          <div className="sched-field-row">
            <label className="sched-field">
              <span>执行权限</span>
              <select value={permissionMode} onChange={e => setPermissionMode(e.target.value)}>
                {PERM_OPTIONS.map(o => (
                  <option key={o.value} value={o.value}>{o.label}</option>
                ))}
              </select>
            </label>

            <label className="sched-field">
              <span>执行模型（可选）</span>
              <select value={model} onChange={e => setModel(e.target.value)}>
                <option value="">跟随默认供应商模型</option>
                {modelOptions.map(m => (
                  <option key={m} value={m}>{m}</option>
                ))}
              </select>
            </label>
          </div>

          <label className="sched-enable-row">
            <input type="checkbox" checked={enabled} onChange={e => setEnabled(e.target.checked)} />
            <span>保存后立即启用该定时任务</span>
          </label>

          {err && <div className="sched-form-err">{err}</div>}
        </div>

        <div className="sched-modal-foot">
          <button className="sched-secondary-btn" onClick={onClose}>取消</button>
          <button className="sched-primary-btn" disabled={saving} onClick={() => void submit()}>
            {saving ? '保存中…' : initial ? '保存修改' : '创建任务'}
          </button>
        </div>
      </div>
    </div>
  )
}
