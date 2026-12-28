/**
 * 手机端「新建任务」BottomSheet —— 选电脑项目目录（只读 /api/fs/browse）、脱敏模型与权限模式，发首条任务
 */

import { useEffect, useState, type FormEvent } from 'react'
import {
  browseDirectoryApi,
  type BrowseDirResponse,
  type PublicProviderCard,
} from '../../api/mobileConnect'
import { IconArrowUp, IconChevronLeft, IconFolder } from '../../components/icons'

export interface MobileNewTaskSheetProps {
  open: boolean
  baseUrl: string
  initialWorkDir?: string
  providers: PublicProviderCard[]
  defaultProviderId: string | null
  defaultPermissionMode: string
  onClose: () => void
  onCreate: (opts: {
    cwd: string
    providerCardId?: string
    model?: string
    permissionMode: string
    initialPrompt: string
  }) => Promise<void>
}

export function MobileNewTaskSheet({
  open,
  baseUrl,
  initialWorkDir,
  providers,
  defaultProviderId,
  defaultPermissionMode,
  onClose,
  onCreate,
}: MobileNewTaskSheetProps) {
  const [cwd, setCwd] = useState(initialWorkDir || '')
  const [browsing, setBrowsing] = useState(false)
  const [dirData, setDirData] = useState<BrowseDirResponse | null>(null)
  const [dirErr, setDirErr] = useState<string | null>(null)
  const [cardId, setCardId] = useState<string>(defaultProviderId ?? providers[0]?.id ?? '')
  const [model, setModel] = useState<string>('')
  const [permissionMode, setPermissionMode] = useState(defaultPermissionMode || 'default')
  const [prompt, setPrompt] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  const selectedCard = providers.find(p => p.id === cardId) ?? providers[0]
  const modelsForCard = (() => {
    if (!selectedCard) return []
    const set = new Set<string>()
    if (selectedCard.defaultModel) set.add(selectedCard.defaultModel)
    for (const m of selectedCard.models ?? []) set.add(m)
    return [...set]
  })()

  useEffect(() => {
    if (!open) return
    setErr(null)
    setBrowsing(false)
    if (initialWorkDir) setCwd(initialWorkDir)
    const targetCard = providers.find(p => p.id === (defaultProviderId ?? providers[0]?.id)) ?? providers[0]
    if (targetCard) {
      setCardId(targetCard.id)
      setModel(targetCard.defaultModel)
    }
    void browseDirectoryApi(baseUrl, initialWorkDir || undefined)
      .then(res => {
        setDirData(res)
        if (!initialWorkDir) setCwd(res.roots[0] || res.path)
      })
      .catch(() => {})
  }, [open, baseUrl, initialWorkDir, providers, defaultProviderId])

  if (!open) return null

  const loadDir = async (target?: string) => {
    setDirErr(null)
    try {
      const res = await browseDirectoryApi(baseUrl, target)
      setDirData(res)
    } catch (e) {
      setDirErr((e as Error).message)
    }
  }

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault()
    if (!cwd.trim()) {
      setErr('请先选择一个电脑目录')
      return
    }
    setSubmitting(true)
    setErr(null)
    try {
      await onCreate({
        cwd: cwd.trim(),
        providerCardId: selectedCard?.id,
        model: model || selectedCard?.defaultModel,
        permissionMode,
        initialPrompt: prompt.trim(),
      })
      setPrompt('')
      onClose()
    } catch (e) {
      setErr((e as Error).message || '创建任务失败')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="m-sheet-backdrop" onClick={() => !submitting && onClose()}>
      <div className="m-sheet tall" onClick={e => e.stopPropagation()}>
        <div className="m-sheet-handle" />
        <div className="m-sheet-head">
          <h3>{browsing ? '选择电脑上的目录' : '新建任务'}</h3>
          <button
            type="button"
            className="m-sheet-close"
            disabled={submitting}
            onClick={() => (browsing ? setBrowsing(false) : onClose())}
          >
            {browsing ? '返回' : '取消'}
          </button>
        </div>

        <div className="m-sheet-body">
          {browsing ? (
            <div className="m-dir-browser">
              {dirData?.roots && dirData.roots.length > 0 && (
                <div className="m-dir-roots">
                  {dirData.roots.map(r => (
                    <button
                      key={r}
                      type="button"
                      className={`m-chip ${dirData.path === r ? 'active' : ''}`}
                      onClick={() => void loadDir(r)}
                    >
                      {r.split(/[\\/]/).filter(Boolean).pop() || r}
                    </button>
                  ))}
                </div>
              )}

              <div className="m-dir-current">
                <code>{dirData?.path || cwd}</code>
                <button
                  type="button"
                  className="m-btn primary sm"
                  onClick={() => {
                    if (dirData?.path) setCwd(dirData.path)
                    setBrowsing(false)
                  }}
                >
                  选此目录
                </button>
              </div>

              {dirErr && <div className="m-gate-status err"><p>{dirErr}</p></div>}

              <div className="m-dir-list">
                {dirData?.parent && (
                  <button type="button" className="m-dir-row" onClick={() => void loadDir(dirData.parent!)}>
                    <IconChevronLeft size={15} />
                    <span>上一级目录</span>
                  </button>
                )}
                {(dirData?.entries ?? []).map(entry => (
                  <div key={entry.path} className="m-dir-row">
                    <button type="button" className="m-dir-open" onClick={() => void loadDir(entry.path)}>
                      <IconFolder size={15} />
                      <span>{entry.name}</span>
                    </button>
                    <button
                      type="button"
                      className="m-text-btn"
                      onClick={() => {
                        setCwd(entry.path)
                        setBrowsing(false)
                      }}
                    >
                      选用
                    </button>
                  </div>
                ))}
              </div>
            </div>
          ) : (
            <form className="m-new-task-form" onSubmit={handleSubmit}>
              <div className="m-field">
                <label>工作目录（电脑）</label>
                <div className="m-dir-pick-row">
                  <code className="m-dir-path">{cwd || '未选择'}</code>
                  <button
                    type="button"
                    className="m-btn secondary sm"
                    onClick={() => {
                      setBrowsing(true)
                      void loadDir(cwd || undefined)
                    }}
                  >
                    浏览目录
                  </button>
                </div>
              </div>

              {providers.length > 0 ? (
                <div className="m-field-grid">
                  <label className="m-field">
                    <span>供应商</span>
                    <select
                      value={cardId}
                      onChange={e => {
                        const next = providers.find(p => p.id === e.target.value)
                        setCardId(e.target.value)
                        if (next) setModel(next.defaultModel)
                      }}
                    >
                      {providers.map(p => (
                        <option key={p.id} value={p.id}>
                          {p.name || p.providerId}
                        </option>
                      ))}
                    </select>
                  </label>
                  <label className="m-field">
                    <span>模型</span>
                    <select value={model} onChange={e => setModel(e.target.value)}>
                      {modelsForCard.map(m => (
                        <option key={m} value={m}>
                          {m}
                        </option>
                      ))}
                    </select>
                  </label>
                </div>
              ) : (
                <div className="m-gate-status err">
                  <p>电脑端尚未同步模型供应商，请先在电脑「设置 → 模型与供应商」中配置。</p>
                </div>
              )}

              <label className="m-field">
                <span>执行权限模式</span>
                <select value={permissionMode} onChange={e => setPermissionMode(e.target.value)}>
                  <option value="default">询问权限（推荐）</option>
                  <option value="acceptEdits">自动接受文件编辑</option>
                  <option value="plan">计划模式（只读，方案审批后执行）</option>
                  <option value="dontAsk">拒绝未批准操作</option>
                </select>
              </label>

              <label className="m-field">
                <span>任务指令（可留空先建空白对话）</span>
                <textarea
                  rows={4}
                  placeholder="告诉电脑上的 Mutark 你想完成什么…"
                  value={prompt}
                  onChange={e => setPrompt(e.target.value)}
                />
              </label>

              {err && <div className="m-gate-status err"><p>{err}</p></div>}

              <button type="submit" className="m-btn primary lg" disabled={submitting || !cwd.trim() || providers.length === 0}>
                <IconArrowUp size={16} />
                {submitting ? '正在创建…' : prompt.trim() ? '开始任务' : '创建对话'}
              </button>
            </form>
          )}
        </div>
      </div>
    </div>
  )
}
